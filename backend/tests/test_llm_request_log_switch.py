"""Exercise the chat request builder and real JSON writer using only temporary files."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from test_flops_agent_hooks import _mk_runner
from agent.conversation_system import flops_runner
from agent.llm_system import request_log


@pytest.fixture
def capture(monkeypatch, tmp_path):
    monkeypatch.setattr(request_log, "LOGS_DIR", tmp_path)
    real_writer = request_log.write_llm_request_log

    def checked_writer(**kwargs):
        assert kwargs["force"] is True
        real_writer(**kwargs)

    monkeypatch.setattr(flops_runner, "write_llm_request_log", checked_writer)
    stubs = {
        "maybe_apply_dashscope_context_cache": lambda msgs, model: msgs,
        "wire_assistant_messages_for_model": lambda model, msgs, **kw: msgs,
        "strip_image_url_parts_for_nonvision_model": lambda msgs, model: msgs,
        "materialize_image_urls_as_base64_for_model": lambda msgs, model: msgs,
        "convert_nonfirst_system_to_user_for_local_models": lambda msgs, model: msgs,
        "balance_tool_calls_for_wire": lambda msgs: msgs,
        "stream_extra_kwargs_for_usage": lambda model: {},
        "get_model_vision_capabilities": lambda model: {},
        "thinking_kwargs_smart": lambda model, **kw: {},
        "default_thinking_strength_for_model": lambda model, **kw: "off",
        "get_litellm_model_and_kwargs": lambda model: (model, {}),
    }
    for name, stub in stubs.items():
        monkeypatch.setattr(flops_runner, name, stub)

    # Guard the real writer's file opens, including any accidental production path.
    from pathlib import Path
    original_open = Path.open
    writes = []

    def guarded_open(path, mode="r", *args, **kwargs):
        if any(flag in mode for flag in "wax+"):
            assert path.parent == tmp_path / "llm_logs_raw"
            writes.append(path)
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded_open)

    def make_runner(cid, meta):
        runner = _mk_runner()
        runner.session = SimpleNamespace(meta=dict(meta))
        runner.user_id = "request_log_test_user"
        runner.conversation_id = cid
        runner.model_for_user = "request-log-test-model"
        runner.step = 0
        runner._step_system_content = "test system prompt"
        runner.available_tools = [{"type": "function", "function": {
            "name": "test_tool", "parameters": {"type": "object", "properties": {}}
        }}]

        async def project_messages():
            return [{"role": "user", "content": "isolated test message"}]

        runner.project_messages = project_messages
        return runner

    def build(runner):
        return asyncio.run(runner._build_completion_kw())

    yield make_runner, build, writes
    assert set(tmp_path.rglob("*.json")) == set(writes)


@pytest.mark.parametrize("global_enabled,meta,expected", [
    (False, {}, False),
    (False, {"llm_request_log": False}, False),
    (False, {"llm_request_log": True}, True),
    (True, {}, True),
    (True, {"llm_request_log": False}, True),
    (True, {"llm_request_log": True}, True),
    (False, {"llm_request_log": "true"}, False),
])
def test_request_log_switch(capture, monkeypatch, global_enabled, meta, expected):
    monkeypatch.setattr(request_log, "FLOPS_DEBUG_LLM_LOGS", global_enabled)
    make_runner, build, writes = capture
    request = build(make_runner("request_log_switch_test", meta))
    assert len(writes) == int(expected)
    if expected:
        payload = json.loads(writes[0].read_text())
        assert payload["conversation_id"] == "request_log_switch_test"
        assert payload["messages"] == request["messages"]
        assert payload["tools"] == request["tools"]


def test_request_log_isolated_and_stops_after_explicit_false(capture, monkeypatch):
    monkeypatch.setattr(request_log, "FLOPS_DEBUG_LLM_LOGS", False)
    make_runner, build, writes = capture
    target = make_runner("request_log_target_test", {"llm_request_log": True})
    other = make_runner("request_log_unrelated_test", {})
    build(target)
    build(other)
    assert len(writes) == 1
    assert json.loads(writes[0].read_text())["conversation_id"] == target.conversation_id

    # Exercise the actual merge-refresh path on the same running session.
    target.runtime.database = SimpleNamespace(load_meta=lambda *a, **kw: {"llm_request_log": False})
    target._refresh_meta_from_database()
    assert target.session.meta["llm_request_log"] is False
    build(target)
    build(other)
    assert len(writes) == 1


@pytest.mark.parametrize("model", ["test-owner:suanli-guochan/qwen/qwen3.8-27b", "flops/qwen3.8"])
def test_strict_template_conversion_runs_after_rescue(capture, monkeypatch, model):
    from agent.llm_system.wire_prep import convert_nonfirst_system_to_user_for_local_models
    monkeypatch.setattr(flops_runner, "convert_nonfirst_system_to_user_for_local_models",
                        convert_nonfirst_system_to_user_for_local_models)
    monkeypatch.setattr(request_log, "FLOPS_DEBUG_LLM_LOGS", False)
    make_runner, build, _writes = capture
    runner = make_runner("strict_template_rescue_test", {})
    runner.model_for_user = model
    runner.reply_rescue = {"mode": "system_nudge", "reasoning": "test reasoning",
                          "drop_tools": False, "overrides": {}, "applied": False}
    result = build(runner)
    assert runner.reply_rescue["applied"]
    assert result["messages"][0]["role"] == "system"
    assert all(m["role"] != "system" for m in result["messages"][1:])
    assert result["messages"][-1]["role"] == "user"
    assert "test reasoning" in result["messages"][-1]["content"]
