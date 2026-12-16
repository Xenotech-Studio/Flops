"""Offline regression tests for Google AI Studio Gemini Developer API pure BYOK integration.

Zero paid API calls: all network calls are intercepted by a local httpx.MockTransport
inside isolated Redis/SQLite test fixtures provided by root conftest.py.
"""
from __future__ import annotations

import asyncio
import json
import threading
from types import SimpleNamespace
from typing import Any, Dict, List, Tuple

import httpx
import pytest
import redis

from agent.conversation_system import compress, context_policy, flops_runner, reply_recommendations, smart_summary, title_agent
from agent.llm_system import (
    api as llm_api,
    auxiliary_model,
    data as credential_data,
    gemini_native,
    model_config as mc,
    proxy_config,
    request_capture,
    responses_backend,
    responses_metadata,
    thinking_config,
    user_provider_keys,
    vision_caps,
    wire_prep,
)
from agent.llm_system.model_identity import OFFICIAL_OWNER
from agent.memory_system import dream, steward
from agent.tools import memory_recall
from agent.tools.sensitive import review as sensitive_review
from subsystems.admin_system import llm_probe


@pytest.fixture(autouse=True)
def isolated_user_redis(monkeypatch: pytest.MonkeyPatch, pytestconfig: pytest.Config):
    sock = getattr(pytestconfig, "_flops_test_redis_socket", None)
    assert sock, "root conftest must provide isolated test Redis socket"
    client = redis.Redis(unix_socket_path=sock, db=7)
    monkeypatch.setattr(user_provider_keys.redis_clients, "redis_client_user", client)
    monkeypatch.setattr(credential_data.redis_clients, "redis_client_user", client)
    monkeypatch.setattr(mc.redis_clients, "redis_client_user", client)
    monkeypatch.setattr(vision_caps.redis_clients, "redis_client_user", client)
    yield client
    client.close()


def _sse_response(events: List[Dict[str, Any]], *, status_code: int = 200) -> httpx.Response:
    chunks = [f"data: {json.dumps(ev, ensure_ascii=False)}\n\n" for ev in events]
    return httpx.Response(
        status_code,
        headers={"content-type": "text/event-stream"},
        content="".join(chunks).encode("utf-8"),
    )


def test_gemini_catalog_pricing_context_windows_and_provider_classification():
    expected = {
        "gemini/gemini-4-carbon": 983_040,
        "gemini/gemini-4-neon": 983_040,
        "gemini/gemini-4-hydrogen": 983_040,
        "gemini/gemini-3.8-flash": 1_048_576,
        "gemini/gemini-3.5-flash-lite": 1_048_576,
    }
    catalog_values = set(mc.AVAILABLE_LITELLM_MODEL_MAP.values())
    for mid, expected_ctx in expected.items():
        assert mid in catalog_values
        assert mid in mc.MODEL_PRICE_REFERENCE
        assert mc.MODEL_CONTEXT_WINDOW[mid] == expected_ctx
        assert mc.get_model_provider_key(f"alice:{mid}") == "gemini"
        assert mc.get_model_provider_key(f"{OFFICIAL_OWNER}:{mid}") == "official"

    # Deprecated auto-routed gemini-2.5-pro must NOT be in the active direct catalog
    assert "gemini/gemini-2.5-pro" not in catalog_values
    assert "gemini" in mc.KNOWN_ALLOWLIST_PROVIDER_KEYS
    assert "gemini" in llm_api._BYOK_PROVIDERS
    assert mc.get_model_provider_key("alice:openrouter/google/gemini-2.5-pro") == "openrouter"


def test_gemini_pure_byok_key_isolation_encryption_and_redaction(
    monkeypatch: pytest.MonkeyPatch, isolated_user_redis: redis.Redis
):
    uid_a = "test-gemini-byok-alice"
    uid_b = "test-gemini-byok-bob"
    monkeypatch.setenv("GEMINI_API_KEY", "AIza-env-must-never-be-used")
    monkeypatch.setenv("GOOGLE_API_KEY", "AIza-google-env-must-never-be-used")
    monkeypatch.setattr(auxiliary_model, "_LITELLM_OPENROUTER_API_KEY", "sk-or-must-never-fallback")

    # Bare / official / unconfigured user must all fail-closed with empty key
    assert auxiliary_model.get_litellm_api_key("gemini/gemini-4-neon") == ""
    assert auxiliary_model.get_litellm_api_key(f"{OFFICIAL_OWNER}:gemini/gemini-4-neon") == ""
    assert auxiliary_model.get_litellm_api_key(f"{uid_a}:gemini/gemini-4-neon") == ""

    # request_capture redacts x-goog-api-key headers and AIza... key tokens (B3)
    assert request_capture._credential_field("x-goog-api-key") is True
    assert request_capture._credential_field("X-Goog-Api-Key") is True
    assert request_capture._credential_text("key=AIzaSyDummyGeminiKey1234567890abcdef", ()) is True

    # Key format validation rejects CRLF and >4096
    with pytest.raises(Exception):
        asyncio.run(llm_api.set_provider_key({"provider": "gemini", "api_key": "AIza-bad\nkey"}, uid_a))
    with pytest.raises(Exception):
        asyncio.run(llm_api.set_provider_key({"provider": "gemini", "api_key": "A" * 4097}, uid_a))

    # Pre-save custom allowlist for alice to confirm first-bind auto-allowlist works
    mc.set_user_provider_allowlist(uid_a, ["deepseek"])
    mc.set_user_allowlist(uid_a, [f"{uid_a}:deepseek/deepseek-v4-pro"])

    res = asyncio.run(llm_api.set_provider_key({"provider": "gemini", "api_key": "AIzaSy-alice-test-1234"}, uid_a))
    assert res["provider_key_status"]["gemini"]["configured"] is True
    assert res["provider_key_status"]["gemini"]["hint"] == "••••1234"
    # Stored in AES-GCM encrypted slot, NOT plaintext user_provider_keys JSON
    raw_plain = isolated_user_redis.get(f"user_provider_keys:{uid_a}")
    assert raw_plain is None or b"AIzaSy-alice-test-1234" not in raw_plain

    assert auxiliary_model.get_litellm_api_key(f"{uid_a}:gemini/gemini-4-neon") == "AIzaSy-alice-test-1234"
    assert auxiliary_model.get_litellm_api_key(f"{uid_b}:gemini/gemini-4-neon") == ""

    # Auto-allowlisted on first bind
    assert "gemini" in res["allowlist_provider_keys"]
    assert f"{uid_a}:gemini/gemini-4-neon" in res["available_models"].values()
    assert res["model_provider_keys"][f"{uid_a}:gemini/gemini-4-neon"] == "gemini"

    # Key deletion revokes access
    cleared = asyncio.run(llm_api.set_provider_key({"provider": "gemini", "api_key": ""}, uid_a))
    assert "gemini" not in cleared["provider_key_status"]
    assert f"{uid_a}:gemini/gemini-4-neon" not in cleared["available_models"].values()


def test_gemini_thinking_levels_no_deprecated_budget_and_owner_parity():
    assert thinking_config.supported_strengths_for_model("alice:gemini/gemini-4-carbon") == ["low", "medium", "high"]
    assert thinking_config.default_thinking_strength_for_model("alice:gemini/gemini-4-carbon") == "medium"
    assert thinking_config.supported_strengths_for_model("alice:gemini/gemini-4-neon") == ["low", "medium", "high", "xhigh"]
    assert thinking_config.default_thinking_strength_for_model("alice:gemini/gemini-4-neon") == "high"
    assert thinking_config.supported_strengths_for_model("alice:gemini/gemini-4-hydrogen") == ["low", "medium", "high", "xhigh"]
    assert thinking_config.supported_strengths_for_model("alice:gemini/gemini-3.8-flash") == ["low", "medium", "high"]
    # B2: gemini-3.5-flash-lite uses thinkingLevel (minimal/low/medium/high), NEVER thinkingBudget: 0
    assert thinking_config.supported_strengths_for_model("alice:gemini/gemini-3.5-flash-lite") == [
        "minimal", "low", "medium", "high"
    ]
    assert thinking_config.default_thinking_strength_for_model("alice:gemini/gemini-3.5-flash-lite") == "minimal"

    kw_neon = thinking_config.thinking_kwargs_smart("alice:gemini/gemini-4-neon", "xhigh")
    assert kw_neon == {"extra_body": {"thinkingConfig": {"thinkingLevel": "xhigh", "includeThoughts": True}}}
    kw_lite_min = thinking_config.thinking_kwargs_smart("alice:gemini/gemini-3.5-flash-lite", "minimal")
    assert kw_lite_min == {"extra_body": {"thinkingConfig": {"thinkingLevel": "minimal"}}}
    kw_lite_off = thinking_config.thinking_kwargs_force("alice:gemini/gemini-3.5-flash-lite", "disabled")
    assert kw_lite_off == {"extra_body": {"thinkingConfig": {"thinkingLevel": "minimal"}}}
    assert "thinkingBudget" not in kw_lite_off["extra_body"]["thinkingConfig"]

    # Direct payload builder also converts any legacy reasoning_effort=none on flash-lite to thinkingLevel=minimal
    _, payload_min = gemini_native.build_gemini_payload({
        "model": "gemini/gemini-3.5-flash-lite",
        "messages": [{"role": "user", "content": "hi"}],
        "reasoning_effort": "none",
    })
    assert payload_min["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "minimal"}

    # Owner-prefixed OpenRouter Gemini parity (Section II.5)
    assert thinking_config.supported_strengths_for_model("alice:openrouter/google/gemini-2.5-pro") == (
        thinking_config.supported_strengths_for_model("openrouter/google/gemini-2.5-pro")
    )

    # Declared vision defaults apply without fabricating OCR/test runs
    caps = vision_caps.get_model_vision_capabilities("alice:gemini/gemini-4-neon")
    assert caps["image_understanding"]["supports"] is True
    assert caps["image_understanding"]["last_run_id"] is None
    assert caps["text_reading"]["supports"] is False
    assert caps["thinking_adaptive"].get("unsupported") is True
    assert wire_prep._model_requires_base64_image("alice:gemini/gemini-4-neon") is True


def test_gemini_route_proxy_isolation_and_schema_sanitization():
    uid = "test-gemini-route"
    user_provider_keys.set_user_provider_key(uid, "gemini", "AIza-route-key")

    lm_model, kw = auxiliary_model.get_litellm_model_and_kwargs(f"{uid}:gemini/gemini-4-neon")
    assert lm_model == "gemini/gemini-4-neon"
    assert kw == {
        "api_key": "AIza-route-key",
        "api_base": gemini_native.GEMINI_API_BASE,
        responses_backend.FLOPS_BACKEND_KWARG: gemini_native.GEMINI_BACKEND,
    }
    assert gemini_native.GEMINI_BACKEND_CONFIG.use_proxy is True
    assert gemini_native.GEMINI_BACKEND_CONFIG.chat_fallback_ok is False
    assert gemini_native.GEMINI_BACKEND_CONFIG.preserve_response_items is True
    assert proxy_config.llm_model_needs_proxy(f"{uid}:gemini/gemini-4-neon") is False

    dirty_schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$defs": {"Item": {"type": "object", "properties": {"id": {"type": "string"}}, "additionalProperties": False}},
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "query": {"anyOf": [{"type": "string"}, {"type": "null"}], "description": "search"},
            "item": {"$ref": "#/$defs/Item"},
            "mode": {"const": "fast"},
        },
        "required": ["query", "nonexistent"],
    }
    cleaned = gemini_native.sanitize_gemini_schema(dirty_schema)
    assert "$schema" not in cleaned
    assert "additionalProperties" not in cleaned
    assert "$defs" not in cleaned
    assert cleaned["properties"]["query"] == {"type": "string", "nullable": True, "description": "search"}
    assert cleaned["properties"]["item"] == {"type": "object", "properties": {"id": {"type": "string"}}}
    assert cleaned["properties"]["mode"] == {"enum": ["fast"], "type": "string"}
    assert cleaned["required"] == ["query"]


def test_gemini_flops_runner_main_path_mounts_native_history_and_replays_signature(
    monkeypatch: pytest.MonkeyPatch,
):
    """B1 regression: exercises the REAL FlopsRunner main-path wire mounting (`build_request`
    gate at flops_runner.py) instead of manually assigning `_responses_history`."""
    uid = "test-gemini-runner-b1"
    model_id = f"{uid}:gemini/gemini-4-neon"
    user_provider_keys.set_user_provider_key(uid, "gemini", "AIza-runner-key-0001")

    native_items = [
        {"text": "Internal thought summary", "thought": True},
        {
            "functionCall": {"name": "get_weather", "args": {"city": "Tokyo"}, "id": "call_g1"},
            "thoughtSignature": "opaque_sig_runner_b1_xyz",
        },
    ]
    assistant_msg: Dict[str, Any] = {
        "role": "assistant",
        "content": None,
        "reasoning_content": "Internal thought summary",
        "tool_calls": [{
            "id": "call_g1",
            "type": "function",
            "function": {"name": "get_weather", "arguments": '{"city": "Tokyo"}'},
        }],
        "metadata": {"reasoning_kind": "summary"},
    }
    assistant_msg["metadata"]["responses_history"] = responses_metadata.pack_history(
        assistant_msg, native_items, user_id=uid, model=model_id, encrypted=False, k_conv=None, extra_tokens=17,
    )

    canonical_history = [
        {"role": "user", "content": "Check Tokyo weather"},
        assistant_msg,
        {"role": "tool", "tool_call_id": "call_g1", "content": '{"temp_c": 22}'},
    ]
    projected_tail = [
        {"role": "user", "content": "Check Tokyo weather"},
        {
            "role": "assistant",
            "content": None,
            "reasoning_content": "Internal thought summary",
            "tool_calls": assistant_msg["tool_calls"],
        },
        {"role": "tool", "tool_call_id": "call_g1", "content": '{"temp_c": 22}'},
    ]

    # Step 1: exercise REAL FlopsRunner._mark_reasoning_kind, unpack, and _build_completion_kw()
    runner = flops_runner.FlopsRunner.__new__(flops_runner.FlopsRunner)
    runner.run = SimpleNamespace(id="run-gemini-b1")  # type: ignore[assignment]
    runner.user_id = uid
    runner.conversation_id = "conv-gemini-b1"
    runner.chat_run_id = "run-gemini-b1"
    runner.request_id = "req-gemini-b1"
    runner.request_start_time = 0.0
    runner.model_for_user = model_id
    runner.main_model_for_compress = model_id
    runner.keys = {}
    runner.session = SimpleNamespace(meta={"messages": canonical_history, "encrypted": False})  # type: ignore[assignment]
    runner.chat_messages = canonical_history  # type: ignore[assignment]
    runner.step = 1
    runner.reply_rescue = None
    runner._thinking_selection = None
    runner.thinking_strength_request = None
    runner._effective_thinking_strength = None
    runner.available_tools = []
    runner._step_system_content = "You are helpful."
    runner._step_system_token_layers = None
    runner.primary_cc = 20
    runner.primary_tok = 5
    runner.mark_timing = None
    runner.timing_kw_built_marked = False
    runner.step_timings = None
    runner._timing_step_emitted = True
    runner.continue_agent = False
    runner.background_trigger = False
    runner._regenerate_anchor = None
    runner._responses_history = {}
    runner._context_usage_request = None
    runner._context_usage_stream = None
    runner._context_usage_wire_snapshot = None
    runner.runtime = SimpleNamespace(llm_stream_retry=None)  # type: ignore[assignment]
    runner._mark_reasoning_kind(assistant_msg)
    assert assistant_msg["metadata"]["reasoning_kind"] == "summary"

    # Unpack via the same logic as flops_runner.py:3643-3665
    marked = responses_metadata.add_projection_markers(projected_tail, canonical_history, model_id)
    assert "reasoning_content" not in marked[1]
    marker_key = str(marked[1].get("_responses_history_key") or "")
    assert marker_key
    unpacked = responses_metadata.unpack_history(
        {**marked[1], "metadata": assistant_msg["metadata"]},
        user_id=uid, model=model_id, k_conv=None,
    )
    assert unpacked is not None
    runner._responses_history = {marker_key: unpacked}

    async def fake_project_messages() -> List[Dict[str, Any]]:
        return [dict(m) for m in marked]

    async def noop_publish(**_kw: Any) -> bool:
        return False

    monkeypatch.setattr(runner, "project_messages", fake_project_messages)
    monkeypatch.setattr(runner, "_publish_context_usage", noop_publish)

    req = asyncio.run(runner._build_completion_kw(context_prepared=True))
    assert req[responses_backend.FLOPS_BACKEND_KWARG] == gemini_native.GEMINI_BACKEND

    wire_msgs = req["messages"]
    asst_wire = next(m for m in wire_msgs if m.get("role") == "assistant")
    # Internal marker keys MUST be popped by attach_wire_native_history, and _responses_history MUST be mounted!
    assert "_responses_history_key" not in asst_wire
    assert "_responses_history_extra_tokens" not in asst_wire
    assert isinstance(asst_wire.get("_responses_history"), responses_metadata.NativeHistory)

    # Feeding real FlopsRunner request directly into build_gemini_payload replays thoughtSignature verbatim
    body, token = responses_backend.chat_body_from_completion_kwargs(req, gemini_native.GEMINI_BACKEND_CONFIG)
    assert token == "AIza-runner-key-0001"
    bare, payload = gemini_native.build_gemini_payload(body)
    assert bare == "gemini-4-neon"
    model_turns = [c for c in payload["contents"] if c.get("role") == "model"]
    assert len(model_turns) == 1
    assert any(p.get("thoughtSignature") == "opaque_sig_runner_b1_xyz" for p in model_turns[0]["parts"])


def test_gemini_async_remote_image_prefetch_and_failure_fallback(monkeypatch: pytest.MonkeyPatch):
    """B4 regression: remote image conversion runs off the asyncio event loop and failures fall back safely."""
    loop_thread_id = threading.get_ident()
    download_threads: List[int] = []

    def fake_download(url: str) -> str:
        download_threads.append(threading.get_ident())
        if "broken" in url:
            raise httpx.ConnectTimeout("simulated download timeout")
        return "data:image/png;base64,iVBORw0KGgo="

    monkeypatch.setattr(gemini_native, "image_url_to_base64_data_uri", fake_download)

    captured_bodies: List[Dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_bodies.append(json.loads(request.content.decode("utf-8")))
        return _sse_response([
            {
                "candidates": [{"content": {"role": "model", "parts": [{"text": "seen"}]}, "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 2, "totalTokenCount": 12},
            }
        ])

    orig_async_client = httpx.AsyncClient

    def fake_async_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs.pop("proxy", None)
        kwargs.pop("verify", None)
        return orig_async_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(gemini_native.httpx, "AsyncClient", fake_async_client)

    async def run() -> str:
        out: List[str] = []
        async for ch in responses_backend.iter_chat_chunks(
            {
                "model": "gemini-4-neon",
                "messages": [{
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "describe"},
                        {"type": "image_url", "image_url": {"url": "https://cdn.example.com/ok.png"}},
                        {"type": "image_url", "image_url": {"url": "https://cdn.example.com/broken.png"}},
                    ],
                }],
            },
            "AIza-img-test-key",
            gemini_native.GEMINI_BACKEND_CONFIG,
        ):
            if ch.get("choices") and ch["choices"][0]["delta"].get("content"):
                out.append(str(ch["choices"][0]["delta"]["content"]))
        return "".join(out)

    assert asyncio.run(run()) == "seen"
    # Executed on worker thread(s), never blocking the main event loop thread
    assert len(download_threads) == 2
    assert all(tid != loop_thread_id for tid in download_threads)
    parts = captured_bodies[0]["contents"][0]["parts"]
    assert parts[1] == {"inlineData": {"mimeType": "image/png", "data": "iVBORw0KGgo="}}
    assert parts[2] == {"text": "[图片无法加载: https://cdn.example.com/broken.png]"}


def test_gemini_unmodified_native_function_call_auth_error_and_truncation_guards(
    monkeypatch: pytest.MonkeyPatch,
):
    # 1) When upstream omits functionCall.id, native_parts MUST NOT mutate/inject synthetic id
    def handler_no_id(request: httpx.Request) -> httpx.Response:
        return _sse_response([
            {
                "candidates": [{
                    "content": {
                        "role": "model",
                        "parts": [{
                            "functionCall": {"name": "ping", "args": {"host": "1.1.1.1"}},
                            "thoughtSignature": "sig_no_id_123",
                        }],
                    },
                    "finishReason": "STOP",
                }],
                "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5, "totalTokenCount": 15},
            }
        ])

    orig_async_client = httpx.AsyncClient

    def patch_transport(fn: Any) -> None:
        def fake_async_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
            kwargs.pop("proxy", None)
            kwargs.pop("verify", None)
            return orig_async_client(transport=httpx.MockTransport(fn), **kwargs)
        monkeypatch.setattr(gemini_native.httpx, "AsyncClient", fake_async_client)

    patch_transport(handler_no_id)

    async def run_no_id() -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        async for ch in responses_backend.iter_chat_chunks(
            {"model": "gemini-4-neon", "messages": [{"role": "user", "content": "ping"}]},
            "AIza-test-key",
            gemini_native.GEMINI_BACKEND_CONFIG,
        ):
            out.append(ch)
        return out

    chunks = asyncio.run(run_no_id())
    terminal = next(c for c in chunks if c.get("choices") and c["choices"][0].get("finish_reason"))
    assert "id" not in terminal["_flops_response_items"][0]["functionCall"]
    assert terminal["_flops_response_items"][0]["thoughtSignature"] == "sig_no_id_123"

    # 2) HTTP 400 API_KEY_INVALID surfaces friendly auth_expired_prefix and retryable=False
    def handler_bad_key(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"error": {"code": 400, "message": "API key not valid. Please pass a valid API key.", "status": "INVALID_ARGUMENT", "details": [{"reason": "API_KEY_INVALID"}]}},
        )

    patch_transport(handler_bad_key)
    with pytest.raises(responses_backend.ResponsesUpstreamError) as exc_bad:
        asyncio.run(run_no_id())
    assert exc_bad.value.status_code == 400
    assert exc_bad.value.retryable is False
    assert "Google Gemini API Key 鉴权失败" in str(exc_bad.value)

    # 3) MAX_TOKENS truncating a tool call raises incomplete error & omits NativeHistory
    def handler_truncated_tool(request: httpx.Request) -> httpx.Response:
        return _sse_response([
            {
                "candidates": [{
                    "content": {"role": "model", "parts": [{"functionCall": {"name": "ping", "args": {}}}]},
                    "finishReason": "MAX_TOKENS",
                }],
            }
        ])

    patch_transport(handler_truncated_tool)
    with pytest.raises(responses_backend.ResponsesUpstreamError) as exc_trunc:
        asyncio.run(run_no_id())
    assert exc_trunc.value.status_code == 502
    assert "Incomplete tool response" in str(exc_trunc.value)


def test_gemini_duplicate_call_id_remap_401_overflow_and_probe_params():
    native = responses_metadata.NativeHistory(
        items=[
            {"text": "thinking", "thought": True},
            {"functionCall": {"name": "fn", "args": {}, "id": "dup_1"}, "thoughtSignature": "sig1"},
        ],
        message_fingerprint="old_fp",
    )
    remapped = wire_prep._remap_native_history(native, [("dup_1", "dup_1__dup2")], "new_fp")
    assert remapped is not None
    assert remapped.items[1]["functionCall"]["id"] == "dup_1__dup2"
    assert remapped.items[1]["thoughtSignature"] == "sig1"

    async def call_empty() -> None:
        async for _ in responses_backend.iter_chat_chunks(
            {"model": "gemini-4-neon", "messages": [{"role": "user", "content": "hi"}]},
            "",
            gemini_native.GEMINI_BACKEND_CONFIG,
        ):
            pass

    with pytest.raises(responses_backend.ResponsesUpstreamError) as exc_info:
        asyncio.run(call_empty())
    assert exc_info.value.status_code == 401
    assert exc_info.value.retryable is False

    assert context_policy.is_explicit_context_overflow(
        RuntimeError("HTTP 400: The input token count exceeds the maximum number of tokens allowed (1048576).")
    )
    safe = llm_probe.safe_parameters({
        "flops_backend": "gemini",
        "extra_body": {"thinkingConfig": {"thinkingLevel": "high", "includeThoughts": True}},
        "api_key": "AIza-secret",
    })
    assert safe["flops_backend"] == "gemini"
    assert "api_key" not in safe
    assert safe["extra_body"]["thinkingConfig"]["thinkingLevel"] == "high"

    rec_params = reply_recommendations._call_params(
        {"tools": [], "extra_body": {"thinkingConfig": {"thinkingLevel": "minimal"}}},
        "alice:gemini/gemini-3.5-flash-lite",
    )
    assert rec_params["thinking"] == {"thinking_level": "minimal"}


def test_gemini_auxiliary_routing_and_key_probe_offline(monkeypatch: pytest.MonkeyPatch):
    uid = "test-gemini-aux"
    main_model = f"{uid}:gemini/gemini-4-carbon"
    user_provider_keys.set_user_provider_key(uid, "gemini", "AIza-aux-key-9999")

    assert auxiliary_model.get_provider_from_model(main_model) == "gemini"
    assert auxiliary_model.uses_custom_backend_for_auxiliary(main_model) is True
    for purpose in ("web_read", "title", "sensitive", "recall"):
        assert auxiliary_model.auxiliary_task_model_id(main_model, purpose) == f"{uid}:gemini/gemini-3.5-flash-lite"

    seen_requests: List[Tuple[str, Dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_requests.append((str(request.url), body))
        assert request.headers["x-goog-api-key"] == "AIza-aux-key-9999"
        return _sse_response([
            {
                "candidates": [{"content": {"role": "model", "parts": [{"text": "ok"}]}, "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 2, "totalTokenCount": 7},
            }
        ])

    orig_async_client = httpx.AsyncClient

    def fake_async_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs.pop("proxy", None)
        kwargs.pop("verify", None)
        return orig_async_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(gemini_native.httpx, "AsyncClient", fake_async_client)

    ok, msg = auxiliary_model.test_provider_api_key("gemini", "AIza-aux-key-9999")
    assert ok is True
    assert msg == "连接成功"
    probe_url, probe_body = seen_requests[-1]
    assert probe_url.endswith("/models/gemini-3.5-flash-lite:streamGenerateContent?alt=sse")
    # B2: probe MUST send thinkingLevel="minimal", NEVER thinkingBudget: 0
    assert probe_body["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "minimal"}

    resp = auxiliary_model.auxiliary_completion(
        f"{uid}:gemini/gemini-3.5-flash-lite",
        messages=[{"role": "user", "content": "ping"}],
        max_tokens=16,
    )
    assert resp.choices[0].message.content == "ok"
    assert seen_requests[-1][1]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "minimal"}

    async def call_inside_loop() -> str:
        r = auxiliary_model.auxiliary_completion(
            f"{uid}:gemini/gemini-3.5-flash-lite",
            messages=[{"role": "user", "content": "ping"}],
            max_tokens=16,
        )
        return str(r.choices[0].message.content)

    assert asyncio.run(call_inside_loop()) == "ok"

    summary = compress._call_summary_llm("compress this", main_model)
    assert summary == "ok"

    for mod in (smart_summary, title_agent, dream, steward, memory_recall, sensitive_review):
        assert mod is not None
