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
            {"flops_backend": "deepseek"}, {"flops_backend": "siwc"}, {},
            {"flops_backend": "deepseek", "api_base": "https://api.deepseek.com/beta"},
        ]:
            chunks = [c async for c in await client.acompletion(model="openai/test", messages=[], **kwargs)]
            assert chunks

    asyncio.run(run())
    assert seen == ["deepseek", "siwc-shim", "litellm", "litellm"]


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
    assert legacy[-1]["choices"][0]["finish_reason"] == "stop"
    assert not any("usage" in c for c in legacy)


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
