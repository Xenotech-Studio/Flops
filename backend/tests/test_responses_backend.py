"""Responses routing and terminal events; live evidence is recorded separately."""
import asyncio

import pytest

from agent.llm_system import auxiliary_model as aux
from agent.llm_system import responses_backend as core, siwc_stream
from agent.llm_system.deepseek_responses import DEEPSEEK_BACKEND_CONFIG as deepseek


def test_deepseek_routing_retains_owner_key_and_chat_fallback(monkeypatch):
    resolved = []

    def key(model, **kwargs):
        resolved.append((model, kwargs))
        return "fixture-key"

    monkeypatch.setattr(aux, "get_litellm_api_key", key)
    monkeypatch.delenv("FLOPS_DEEPSEEK_RESPONSES", raising=False)
    logical = "test-responses-owner:deepseek/deepseek-flash"
    model, kwargs = aux.get_litellm_model_and_kwargs(logical, byok_fallback_user_id="test-admin")
    assert model == "openai/deepseek-flash"
    assert resolved == [(logical, {"byok_fallback_user_id": "test-admin"})]
    assert kwargs["api_key"] == "fixture-key"
    assert core.backend_for_completion_kwargs(kwargs) is deepseek
    assert core.backend_for_completion_kwargs({**kwargs, "api_base": "https://api.deepseek.com/beta"}) is None
    assert core.backend_for_completion_kwargs({**kwargs, "messages": [{"role": "assistant", "prefix": True}]}) is None
    monkeypatch.setenv("FLOPS_DEEPSEEK_RESPONSES", "0")
    assert aux.get_litellm_model_and_kwargs(logical) == (
        "openai/deepseek-flash", {"api_key": "fixture-key", "api_base": "https://api.deepseek.com"},
    )
    assert aux.get_litellm_model_and_kwargs("deepseek/deepseek-v4-pro") == (
        "deepseek/deepseek-v4-pro", {"api_key": "fixture-key"},
    )


def test_stream_router_removes_sentinel_and_preserves_siwc_entry(monkeypatch):
    import server
    from flops_agent import TextStreamChunk

    seen = []

    async def stream():
        yield TextStreamChunk("ok")

    async def responses(config, **kwargs):
        assert core.FLOPS_BACKEND_KWARG not in kwargs
        seen.append(config.name)
        return stream()

    async def siwc(**kwargs):
        assert core.FLOPS_BACKEND_KWARG not in kwargs
        seen.append("siwc-shim")
        return stream()

    async def chat(**kwargs):
        assert core.FLOPS_BACKEND_KWARG not in kwargs
        seen.append("litellm")
        return stream()

    monkeypatch.setattr(server, "_responses_open_stream", responses)
    monkeypatch.setattr(server._FlopsLLMStreamClient, "_siwc_stream", staticmethod(siwc))
    monkeypatch.setattr(server._FlopsLLMStreamClient, "_litellm_stream", staticmethod(chat))
    monkeypatch.setattr(server, "adapt_litellm_stream", lambda s: s)

    async def run():
        client = server._FlopsLLMStreamClient()
        for kwargs in [
            {"flops_backend": "zhipu-coding"}, {"flops_backend": "deepseek"}, {"flops_backend": "siwc"}, {},
            {"flops_backend": "deepseek", "api_base": "https://api.deepseek.com/beta"},
        ]:
            chunks = [c async for c in await client.acompletion(model="openai/test", messages=[], **kwargs)]
            assert chunks

    asyncio.run(run())
    assert seen == ["zhipu-coding", "deepseek", "siwc-shim", "litellm", "litellm"]


def test_truncated_response_retains_usage_and_length(monkeypatch):
    async def events(*args):
        yield {"type": "response.output_text.delta", "delta": "partial"}
        yield {"type": "response.incomplete", "response": {
            "incomplete_details": {"reason": "max_output_tokens"},
            "usage": {"input_tokens": 12, "output_tokens": 16, "total_tokens": 28},
        }}

    monkeypatch.setattr(core, "iter_responses_events", events)

    async def run(config):
        return [c async for c in core.iter_chat_chunks({"model": "test", "messages": []}, "fixture", config)]

    chunks = asyncio.run(run(deepseek))
    assert chunks[-2]["choices"][0]["finish_reason"] == "length"
    assert chunks[-1]["usage"]["total_tokens"] == 28
    legacy = asyncio.run(run(siwc_stream.SIWC_BACKEND_CONFIG))
    assert legacy[-2]["choices"][0]["finish_reason"] == "length"
    assert legacy[-1]["usage"]["total_tokens"] == 28


@pytest.mark.parametrize("terminal", [None, {"type": "response.failed", "response": {"error": {"message": "failed"}}}])
def test_failed_or_cut_stream_cannot_report_success(monkeypatch, terminal):
    async def events(*args):
        yield {"type": "response.output_text.delta", "delta": "partial"}
        if terminal:
            yield terminal

    monkeypatch.setattr(core, "iter_responses_events", events)

    async def run():
        return [c async for c in core.iter_chat_chunks({"model": "test", "messages": []}, "fixture", deepseek)]

    with pytest.raises(core.ResponsesUpstreamError) as exc:
        asyncio.run(run())
    assert exc.value.status_code == 502


def test_thinking_switch_and_nonstream_reasoning(monkeypatch):
    for mode, expected in [("disabled", {"effort": "none"}), ("enabled", None)]:
        payload, _ = core.build_responses_payload({"model": "test", "messages": [], "extra_body": {"thinking": {"type": mode}}}, deepseek)
        assert payload.get("reasoning") == expected

    async def events(*args):
        yield {"type": "response.reasoning_text.delta", "delta": "thinking"}
        yield {"type": "response.output_text.delta", "delta": "answer"}
        yield {"type": "response.completed", "response": {"usage": {"input_tokens": 1, "output_tokens": 2}}}

    monkeypatch.setattr(core, "iter_responses_events", events)
    result = asyncio.run(core.collect_chat_completion({"model": "test", "messages": []}, "fixture", deepseek))
    assert result["choices"][0]["message"] == {"role": "assistant", "content": "answer", "reasoning_content": "thinking"}


def test_zhipu_routing_profile_and_fallback(monkeypatch, caplog):
    from agent.llm_system import thinking_config, zhipu_responses as zhipu
    monkeypatch.setattr(aux, "get_litellm_api_key", lambda *a, **k: "fixture-key")
    monkeypatch.delenv("FLOPS_ZHIPU_RESPONSES", raising=False)
    for slug in ("glm-5.3", "glm-5.3-flash"):
        logical = "test-owner:zhipu-coding/" + slug
        model, kwargs = aux.get_litellm_model_and_kwargs(logical)
        assert model == "openai/" + slug
        assert core.backend_for_completion_kwargs(kwargs) is zhipu.ZHIPU_BACKEND_CONFIG
        assert "extra_headers" not in kwargs
        assert thinking_config._detect_thinking_profile(logical) == "always_on_no_knob"
        assert thinking_config.supported_strengths_for_model(logical) == ["always-on (不可关)"]
        assert thinking_config.default_thinking_strength_for_model(logical) is None
        assert thinking_config.thinking_kwargs_smart(logical) == {}
        payload, _ = core.build_responses_payload({
            "model": slug, "messages": [], "max_tokens": 512, "reasoning_effort": "none",
        }, zhipu.ZHIPU_BACKEND_CONFIG)
        assert "reasoning" not in payload
        assert payload["max_output_tokens"] == 512 and payload["store"] is False
    assert "不支持关闭思考" in caplog.text
    assert core.backend_for_completion_kwargs(aux.get_litellm_model_and_kwargs("zhipu/glm-5.3")[1]) is None
    monkeypatch.setenv("FLOPS_ZHIPU_RESPONSES", "0")
    _, kwargs = aux.get_litellm_model_and_kwargs("zhipu-coding/glm-5.3")
    assert core.backend_for_completion_kwargs(kwargs) is None
    assert kwargs["api_base"] == aux.ZHIPU_CODING_API_BASE


@pytest.mark.parametrize("config", [deepseek, siwc_stream.SIWC_BACKEND_CONFIG])
def test_explicit_none_effort_is_forwarded(config):
    payload, _ = core.build_responses_payload({"reasoning_effort": "none"}, config)
    assert payload["reasoning"] == {"effort": "none"}


@pytest.mark.parametrize("content_type", ["application/json", "text/event-stream"])
@pytest.mark.parametrize("envelope", [
    {"code": 1001, "msg": "原始鉴权错误", "success": False},
    {"error": {"code": "invalid_key", "message": "原始 message"}},
])
def test_http_200_business_error(monkeypatch, content_type, envelope):
    import httpx
    import json
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(
        200, headers={"content-type": content_type}, content=json.dumps(envelope, ensure_ascii=False),
    ))
    monkeypatch.setattr(core.httpx, "AsyncClient", lambda **kw: real_client(transport=transport))

    async def run():
        return [e async for e in core.iter_responses_events({}, "fixture", deepseek)]

    with pytest.raises(core.ResponsesUpstreamError) as exc:
        asyncio.run(run())
    assert exc.value.status_code == 400
    assert json.dumps(envelope, ensure_ascii=False) in str(exc.value)
    assert "终止事件" not in str(exc.value)


@pytest.mark.parametrize("config", [deepseek, siwc_stream.SIWC_BACKEND_CONFIG])
def test_double_error_reports_first_only(monkeypatch, caplog, config):
    async def events(*args):
        yield {"type": "response.failed", "response": {"error": {"message": "first-failure"}}}
        yield {"type": "error", "error": {"message": "second-failure"}}

    monkeypatch.setattr(core, "iter_responses_events", events)

    async def run():
        return [c async for c in core.iter_chat_chunks({}, "fixture", config)]

    if config.legacy_stream_errors:
        asyncio.run(run())
        assert caplog.text.count("first-failure") == 1
        assert "second-failure" not in caplog.text
    else:
        with pytest.raises(core.ResponsesUpstreamError, match="first-failure"):
            asyncio.run(run())


def test_opaque_negative_call_id_roundtrip(monkeypatch):
    call_id = "call_-708123456789"

    async def events(*args):
        yield {"type": "response.output_item.added", "item": {
            "id": "fc_distinct_item", "call_id": call_id, "type": "function_call", "name": "lookup",
        }}
        yield {"type": "response.function_call_arguments.delta", "item_id": "fc_distinct_item", "delta": '{"id":7}'}
        yield {"type": "response.completed", "response": {}}

    monkeypatch.setattr(core, "iter_responses_events", events)
    result = asyncio.run(core.collect_chat_completion({}, "fixture", deepseek))
    msg = result["choices"][0]["message"]
    assert msg["tool_calls"][0]["id"] == call_id
    payload, _ = core.build_responses_payload({"messages": [msg, {
        "role": "tool", "tool_call_id": call_id, "content": "purple moon",
    }]}, deepseek)
    calls = [x for x in payload["input"] if x["type"] in ("function_call", "function_call_output")]
    assert len(calls) == 2
    assert all(x["call_id"] == call_id for x in calls)


def test_llm_streams_share_one_ssl_context(monkeypatch):
    """Each stream builds a client; the CA bundle must load once, not per call."""
    import httpx
    import ssl
    from agent.llm_system import tls_context

    monkeypatch.setattr(tls_context, "_context", None)
    built = []
    real_create = httpx.create_ssl_context

    def counting_create(*args, **kwargs):
        built.append(kwargs)
        return real_create(*args, **kwargs)

    monkeypatch.setattr(tls_context.httpx, "create_ssl_context", counting_create)
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(
        200, headers={"content-type": "application/json"}, content=b'{"error": {"code": "x"}}',
    ))
    seen = []

    def client(**kw):
        seen.append(kw.get("verify"))
        return real_client(transport=transport)

    monkeypatch.setattr(core.httpx, "AsyncClient", client)

    async def run():
        return [e async for e in core.iter_responses_events({}, "fixture", deepseek)]

    for _ in range(2):
        with pytest.raises(core.ResponsesUpstreamError):
            asyncio.run(run())
    assert len(seen) == 2 and isinstance(seen[0], ssl.SSLContext) and seen[0] is seen[1]
    assert built == [{"trust_env": False}]
