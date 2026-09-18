"""Regression coverage for the title mini-agent's auxiliary-model wiring."""
import json
import logging
import os
import sys
from types import SimpleNamespace

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from agent.conversation_system import title_agent as T  # noqa: E402


def _tool_call_response(args):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
        content=None,
        tool_calls=[SimpleNamespace(function=SimpleNamespace(arguments=json.dumps(args)))],
    ))])


def test_title_agent_reattaches_main_model_owner(monkeypatch):
    """auxiliary_task_litellm_bundle must be called with the *main* model id (owner-carrying),
    not the bare auxiliary market id — otherwise BYOK users lose their key (same bug class as
    smart_summary's owner-loss fix)."""
    bundle_calls = []

    def fake_bundle(main_model_id, purpose):
        bundle_calls.append((main_model_id, purpose))
        return SimpleNamespace(litellm_model="provider/model", api_key="k", api_base=None)

    monkeypatch.setattr(T, "_get_auxiliary_model_id", lambda *_a: "aux-model")
    monkeypatch.setattr(T, "_auxiliary_task_litellm_bundle", fake_bundle)
    monkeypatch.setattr(T, "temperature_kwargs", lambda *_a: {})
    monkeypatch.setattr(T, "_maybe_apply_dashscope_context_cache", lambda msgs, _mid: msgs)
    monkeypatch.setattr(
        T.litellm, "completion",
        lambda **_kw: _tool_call_response({"need_update": True, "new_title": "新标题"}),
    )
    monkeypatch.setattr(T, "parse_usage_from_chunk_or_response", lambda _r: None)

    need_update, new_title, _usage = T._suggest_conversation_title_sync(
        "旧标题", [{"role": "user", "content": "帮我把标题改一下"}],
        "req-1", 0.0, "byok_user:zhipu-coding/glm-5.3-flash",
    )

    assert need_update is True
    assert new_title == "新标题"
    assert bundle_calls == [("byok_user:zhipu-coding/glm-5.3-flash", "title")]


def test_title_agent_logs_exception_type_on_failure(monkeypatch, caplog):
    """Failures must not collapse to a bare four-character 'failed' message — the exception
    type + text should land in the log so BYOK credential failures are diagnosable."""

    def boom(**_kw):
        raise RuntimeError("Missing credentials for provider")

    monkeypatch.setattr(T, "_get_auxiliary_model_id", lambda *_a: "aux-model")
    monkeypatch.setattr(
        T, "_auxiliary_task_litellm_bundle",
        lambda *_a: SimpleNamespace(litellm_model="provider/model", api_key="k", api_base=None),
    )
    monkeypatch.setattr(T, "temperature_kwargs", lambda *_a: {})
    monkeypatch.setattr(T, "_maybe_apply_dashscope_context_cache", lambda msgs, _mid: msgs)
    monkeypatch.setattr(T.litellm, "completion", boom)
    monkeypatch.setattr(T, "get_time_offset", lambda _t: "+0ms")

    with caplog.at_level(logging.WARNING):
        need_update, new_title, usage = T._suggest_conversation_title_sync(
            "旧标题", [{"role": "user", "content": "帮我把标题改一下"}],
            "req-2", 0.0, "main-model",
        )

    assert (need_update, new_title, usage) == (False, None, None)
    assert any("RuntimeError" in r.message and "Missing credentials" in r.message for r in caplog.records)
