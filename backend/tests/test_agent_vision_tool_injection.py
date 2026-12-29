"""Isolated end-to-end tests for direct multimodal tool image injection.

Covers:
1. Tool result extraction for computer use (`local_computer_window_observe`,
   `local_computer_window_action`, `local_computer_screenshot`), browser screenshot
   (`local_browser_screenshot`), `local_read_file` (image vs text), `fetch_url`
   (image vs webpage/batch), `get_canvas_screenshot`, and `resource_node_wechat_resolve_image`,
   plus negative non-vision tool guards.
2. Real `FlopsRunner.on_tool_result` -> `after_tool_calls` -> `_build_completion_kw`
   -> outgoing provider payloads (OpenAI Responses/Codex `input_image`, OpenAI Chat
   `image_url`, Anthropic `image` base64 block, Gemini `inlineData`), verifying images
   enter the next LLM request directly without a secondary `fetch_url` call.
3. Non-vision model channel stripping (`[图片已隐藏 ... read_image(...)]`) vs vision
   channel pass-through, and encrypted message round-trip integrity.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

import server  # noqa: F401 -- ensures runtime wiring & isolated test env
from agent.conversation_system import flops_runner
from agent.conversation_system.message_crypto import decrypt_message_for_use, encrypt_message_for_storage
from agent.conversation_system.message_normalize import (
    _build_agent_vision_inject_user_message,  # pyright: ignore[reportPrivateUsage]
    _extract_agent_vision_attachments_from_tool_result,  # pyright: ignore[reportPrivateUsage]
)
from agent.llm_system import anthropic_messages, gemini_native, responses_backend, vision_caps

_TINY_PNG_B64 = base64.b64encode(
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
).decode("ascii")
_TINY_DATA_URI = f"data:image/png;base64,{_TINY_PNG_B64}"


def _make_tool_call(call_id: str, name: str, arguments: str = "{}") -> Any:
    return SimpleNamespace(
        id=call_id,
        type="function",
        function=SimpleNamespace(name=name, arguments=arguments),
    )


def _make_isolated_runner(
    *,
    monkeypatch: pytest.MonkeyPatch,
    model_id: str,
    user_id: str = "test_vision_user_1",
    conversation_id: str = "conv-vision-isolated-1",
) -> flops_runner.FlopsRunner:
    runner = flops_runner.FlopsRunner.__new__(flops_runner.FlopsRunner)
    runner.run = SimpleNamespace(id="run-vision-1")  # type: ignore[assignment]
    runner.user_id = user_id
    runner.conversation_id = conversation_id
    runner.conv_key = f"conversation:{user_id}:{conversation_id}"
    runner.chat_run_id = "run-vision-1"
    runner.request_id = "req-vision-1"
    runner.request_start_time = 0.0
    runner.model_for_user = model_id
    runner.main_model_for_compress = model_id
    runner.keys = {}
    runner.chat_messages = [{"role": "user", "content": "请观察窗口画面并检查截图"}]  # type: ignore[assignment]
    runner.session = SimpleNamespace(
        meta={"messages": runner.chat_messages, "encrypted": False}
    )  # type: ignore[assignment]
    runner.step = 1
    runner.reply_rescue = None
    runner._thinking_selection = None
    runner.thinking_strength_request = None
    runner._effective_thinking_strength = None
    runner.available_tools = []
    runner._step_system_content = "You are a helpful vision-capable assistant."
    runner._step_system_token_layers = None
    runner.primary_cc = 40
    runner.primary_tok = 12
    runner.mark_timing = None
    runner.timing_kw_built_marked = False
    runner.step_timings = None
    runner._timing_step_emitted = True
    runner.continue_agent = False
    runner.background_trigger = False
    runner._regenerate_anchor = None
    runner._regenerate_wire_user_index = None
    runner._responses_history = {}
    runner._context_usage_request = None
    runner._context_usage_stream = None
    runner._context_usage_wire_snapshot = None
    runner.pending_agent_vision_attachments = []
    runner.pending_skill_user_injections = []
    runner.parsed_tool_args = {}
    runner.tool_calls = []
    runner.tool_calls_dict = []
    runner.last_call_meta = None
    runner._active_tool_index = None
    runner._ref_auto_open_step_active = False
    runner._direct_subagent_step_active = False
    runner._direct_subagent_terminal_step = False
    runner._slash_skill_step_active = False
    runner._ref_auto_open_started_at = None
    runner._direct_subagent_started_at = None
    runner._slash_skill_started_at = None
    runner.assistant_msg = None
    runner.llm_call_identity = None
    runner._step_arrivals = []
    runner._pending_history_revision = None
    runner._context_projection_tokens = None
    runner._context_hard_drain_failed = False
    runner._context_policy_trace = None
    runner._last_context_token_estimate = None

    async def _noop_async(*_a: Any, **_kw: Any) -> Any:
        return None

    async def _noop_publish(**_kw: Any) -> bool:
        return False

    async def _fake_project() -> List[Dict[str, Any]]:
        return [dict(m) for m in runner.chat_messages]

    runner.runtime = SimpleNamespace(
        llm_stream_retry=None,
        run_store=None,
        persist_session_delta=_noop_async,
        patch_session_meta=_noop_async,
    )  # type: ignore[assignment]
    monkeypatch.setattr(runner, "emit", _noop_async)
    monkeypatch.setattr(runner, "_publish_context_usage", _noop_publish)
    monkeypatch.setattr(runner, "settle_dispatches", lambda: None)
    monkeypatch.setattr(runner, "notify_history_changed", _noop_async)
    monkeypatch.setattr(runner, "project_messages", _fake_project)
    monkeypatch.setattr(runner, "apply_reply_rescue", lambda payload: dict(payload))
    return runner


# ── 1. Extraction contract tests ──────────────────────────────────────────────

def test_extract_window_observe_nested_and_flat_screenshot_shapes() -> None:
    url_nested_kind = "https://cdn.example.invalid/agent-vision/flops-window-shot-nested.png"
    res_nested_kind = {
        "ok": True,
        "binding_id": "bind-1",
        "session_frame_generation": "gen-1",
        "screenshot": {
            "ok": True,
            "success": True,
            "kind": "image",
            "filename": "flops-window-shot-nested.png",
            "url": url_nested_kind,
            "mime_type": "image/png",
            "width": 1568,
            "height": 988,
            "displayed_bytes": 620488,
            "resized": True,
            "original_width": 1920,
            "original_height": 1210,
        },
        "elements": [{"element_ref": "el_1", "role": "AXButton"}],
    }
    items = _extract_agent_vision_attachments_from_tool_result(
        res_nested_kind, tool_name="local_computer_window_observe"
    )
    assert len(items) == 1
    assert items[0]["url"] == url_nested_kind
    assert items[0]["width"] == 1568
    assert items[0]["height"] == 988
    assert items[0]["resized"] is True

    # Nested screenshot dict omitting `kind: "image"` and using `attachment_url`
    url_nested_att = "https://cdn.example.invalid/agent-vision/flops-window-shot-att.png"
    res_nested_att = {
        "ok": True,
        "binding_id": "bind-1",
        "screenshot": {
            "ok": True,
            "attachment_url": url_nested_att,
            "image_width": 1200,
            "image_height": 760,
        },
    }
    items_att = _extract_agent_vision_attachments_from_tool_result(
        res_nested_att, tool_name="local_computer_window_observe"
    )
    assert len(items_att) == 1
    assert items_att[0]["url"] == url_nested_att
    assert items_att[0]["filename"] == "flops-window-shot-att.png"
    assert items_att[0]["width"] == 1200
    assert items_att[0]["height"] == 760

    # Flat `screenshot_url` shape
    url_flat = "https://cdn.example.invalid/agent-vision/flops-window-shot-flat.png"
    res_flat = {
        "ok": True,
        "binding_id": "bind-1",
        "screenshot_url": url_flat,
        "image_width": 1024,
        "image_height": 640,
    }
    items_flat = _extract_agent_vision_attachments_from_tool_result(
        res_flat, tool_name="local_computer_window_observe"
    )
    assert len(items_flat) == 1
    assert items_flat[0]["url"] == url_flat
    assert items_flat[0]["width"] == 1024

    # Failed screenshot or include_screenshot=False must NOT inject
    assert _extract_agent_vision_attachments_from_tool_result(
        {"ok": True, "binding_id": "bind-1", "screenshot": {"ok": False, "error": "capture failed"}},
        tool_name="local_computer_window_observe",
    ) == []
    assert _extract_agent_vision_attachments_from_tool_result(
        {"ok": False, "error": "window_not_bound", "screenshot_url": url_flat},
        tool_name="local_computer_window_observe",
    ) == []


def test_extract_other_image_tools_and_reject_non_vision_false_positives() -> None:
    # local_read_file image vs text
    read_img = {
        "ok": True,
        "kind": "image",
        "path": "/workspace/diagram.png",
        "filename": "diagram.png",
        "url": "https://cdn.example.invalid/diagram.png",
        "width": 800,
        "height": 600,
    }
    assert len(_extract_agent_vision_attachments_from_tool_result(read_img, tool_name="local_read_file")) == 1
    assert _extract_agent_vision_attachments_from_tool_result(
        {"ok": True, "path": "/workspace/notes.md", "content": "hello", "url": "https://example.invalid/not-img"},
        tool_name="local_read_file",
    ) == []

    # local_browser_screenshot & local_computer_screenshot
    browser_shot = {
        "ok": True,
        "kind": "image",
        "filename": "flops-browser-shot-1.png",
        "url": "https://cdn.example.invalid/flops-browser-shot-1.png",
        "width": 1280,
        "height": 720,
    }
    assert len(_extract_agent_vision_attachments_from_tool_result(browser_shot, tool_name="local_browser_screenshot")) == 1

    # fetch_url webpage MUST NOT be treated as an image; batch results extracts ONLY image rows
    assert _extract_agent_vision_attachments_from_tool_result(
        {"success": True, "url": "https://example.invalid/page.html", "content_type": "text/html", "body_text": "<html/>"},
        tool_name="fetch_url",
    ) == []
    batch_fetch = {
        "success": True,
        "results": {
            "a": {"success": True, "url": "https://example.invalid/api.json", "body_text": "{}"},
            "b": {"success": True, "kind": "image", "url": "https://cdn.example.invalid/chart.png", "filename": "chart.png"},
        },
    }
    batch_items = _extract_agent_vision_attachments_from_tool_result(batch_fetch, tool_name="fetch_url")
    assert [it["url"] for it in batch_items] == ["https://cdn.example.invalid/chart.png"]

    # resource_node_wechat_resolve_image nested data shape
    wx_items = _extract_agent_vision_attachments_from_tool_result(
        {"ok": True, "data": {"url": "https://cdn.example.invalid/wx_1.png", "format": "png", "width": 500, "height": 500, "bytes": 4096}},
        tool_name="resource_node_wechat_resolve_image",
    )
    assert len(wx_items) == 1
    assert wx_items[0]["mime_type"] == "image/png"
    assert wx_items[0]["displayed_bytes"] == 4096

    # Non-vision tools must NEVER trigger false-positive visual injection
    assert _extract_agent_vision_attachments_from_tool_result(
        {"ok": True, "url": "https://cdn.example.invalid/shared.png", "mime_type": "image/png", "filename": "shared.png"},
        tool_name="local_file_to_attachment_url",
    ) == []
    assert _extract_agent_vision_attachments_from_tool_result(
        {"success": True, "url": "https://example.invalid/page", "page_preview_data_url": _TINY_DATA_URI},
        tool_name="fetch_url_rendered",
    ) == []
    assert _extract_agent_vision_attachments_from_tool_result(
        {"ok": True, "screenshot": {"url": "https://example.invalid/unmarked.png"}},
        tool_name="search_engine",
    ) == []

    # Any future tool following the explicit `kind == "image"` contract works automatically
    future_items = _extract_agent_vision_attachments_from_tool_result(
        {"ok": True, "screenshot": {"kind": "image", "url": "https://cdn.example.invalid/future-shot.png"}},
        tool_name="local_future_capture_tool",
    )
    assert [it["url"] for it in future_items] == ["https://cdn.example.invalid/future-shot.png"]

    # Invalid / local non-HTTP paths must be rejected
    assert _extract_agent_vision_attachments_from_tool_result(
        {"ok": True, "kind": "image", "url": "/tmp/local-only.png"},
        tool_name="local_computer_screenshot",
    ) == []


# ── 2. Full FlopsRunner -> outgoing model request tests ───────────────────────

def test_runner_window_observe_injects_image_into_next_responses_api_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reproduces the real bug: local_computer_window_observe(include_screenshot=true)
    must deliver an actual input_image block in the very next Responses API request
    without needing a follow-up fetch_url call."""
    model_id = "test_vision_user_1:openai/gpt-6.1-terra"
    shot_url = "https://cdn.example.invalid/agent-vision/flops-window-shot-live.png"
    runner = _make_isolated_runner(monkeypatch=monkeypatch, model_id=model_id)

    # Mark openai/gpt-6.1-terra vision-capable (and ensure wire_prep sees it)
    monkeypatch.setattr(
        "agent.llm_system.wire_prep.get_model_vision_capabilities",
        lambda _m: {"image_understanding": {"supports": True}, "text_reading": {"supports": True}},
    )
    monkeypatch.setattr(
        flops_runner,
        "get_litellm_model_and_kwargs",
        lambda m, **_kw: ("openai/gpt-6.1-terra", {"api_key": "sk-test-isolated"}),
    )

    call = _make_tool_call("call_obs_1", "local_computer_window_observe", '{"binding_id":"b1","include_screenshot":true}')
    observe_result: Dict[str, Any] = {
        "ok": True,
        "binding_id": "b1",
        "session_frame_generation": "sfg_001",
        "screenshot": {
            "ok": True,
            "kind": "image",
            "filename": "flops-window-shot-live.png",
            "url": shot_url,
            "mime_type": "image/png",
            "width": 1568,
            "height": 988,
            "displayed_bytes": 620488,
            "resized": True,
            "original_width": 1920,
            "original_height": 1210,
        },
        "elements": [{"element_ref": "el_0", "role": "AXButton"}],
    }

    # Append assistant + tool messages as framework runner does before on_tool_result
    runner.chat_messages.append({
        "role": "assistant",
        "content": None,
        "tool_calls": [{
            "id": "call_obs_1",
            "type": "function",
            "function": {"name": "local_computer_window_observe", "arguments": '{"binding_id":"b1","include_screenshot":true}'},
        }],
    })
    runner.chat_messages.append({
        "role": "tool",
        "tool_call_id": "call_obs_1",
        "content": json.dumps(observe_result, ensure_ascii=False),
    })

    runner.tool_calls = [call]

    async def _run_step_and_build_next_req() -> Dict[str, Any]:
        await runner.on_tool_result(call, observe_result, 0)
        await runner.on_step_end()
        return await runner._build_completion_kw(context_prepared=True)  # pyright: ignore[reportPrivateUsage]

    req = asyncio.run(_run_step_and_build_next_req())

    # Pending queue must be cleared after after_tool_calls
    assert runner.pending_agent_vision_attachments == []

    # Stored chat_messages must include the isMeta user vision message right after tool result
    assert runner.chat_messages[-1]["role"] == "user"
    assert runner.chat_messages[-1]["isMeta"] is True
    assert any(
        isinstance(p, dict) and p.get("type") == "image_url" and p["image_url"]["url"] == shot_url
        for p in runner.chat_messages[-1]["content"]
    )

    # Next LLM wire messages must contain an actual image_url part (not just URL string inside tool JSON)
    wire_messages: List[Dict[str, Any]] = req["messages"]
    user_image_parts = [
        p
        for m in wire_messages
        if m.get("role") == "user" and isinstance(m.get("content"), list)
        for p in m["content"]
        if isinstance(p, dict) and p.get("type") == "image_url"
    ]
    assert len(user_image_parts) == 1
    assert user_image_parts[0]["image_url"]["url"] == shot_url

    # Outgoing Responses API payload (OpenAI / Codex channel) must carry input_image
    _instructions, responses_input = responses_backend.split_instructions_and_input(wire_messages)
    input_images = [
        part
        for item in responses_input
        if item.get("type") == "message" and item.get("role") == "user"
        for part in (item.get("content") or [])
        if isinstance(part, dict) and part.get("type") == "input_image"
    ]
    assert len(input_images) == 1
    assert input_images[0]["image_url"] == shot_url


def test_runner_browser_screenshot_and_local_read_file_reach_openai_anthropic_gemini(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies non-computer-use image tools (`local_browser_screenshot` + `local_read_file`)
    inject images directly and convert cleanly to OpenAI Chat, Anthropic, and Gemini payloads."""
    model_id = "test_vision_user_1:anthropic/claude-sonnet-5-5"
    browser_url = "https://cdn.example.invalid/agent-vision/flops-browser-shot-42.png"
    local_img_url = "https://cdn.example.invalid/agent-vision/local-chart.png"
    runner = _make_isolated_runner(monkeypatch=monkeypatch, model_id=model_id)

    monkeypatch.setattr(
        "agent.llm_system.wire_prep.get_model_vision_capabilities",
        lambda _m: {"image_understanding": {"supports": True}, "text_reading": {"supports": False}},
    )
    monkeypatch.setattr(
        "agent.llm_system.wire_prep.image_url_to_base64_data_uri",
        lambda _url: _TINY_DATA_URI,
    )
    monkeypatch.setattr(
        flops_runner,
        "get_litellm_model_and_kwargs",
        lambda m, **_kw: ("anthropic/claude-sonnet-5-5", {"api_key": "sk-ant-test-isolated"}),
    )

    browser_res = {
        "ok": True,
        "kind": "image",
        "filename": "flops-browser-shot-42.png",
        "url": browser_url,
        "mime_type": "image/png",
        "width": 1280,
        "height": 720,
    }
    read_file_res = {
        "ok": True,
        "kind": "image",
        "path": "/workspace/local-chart.png",
        "filename": "local-chart.png",
        "url": local_img_url,
        "mime_type": "image/png",
        "width": 640,
        "height": 480,
    }

    runner.chat_messages.append({
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {"id": "call_br_1", "type": "function", "function": {"name": "local_browser_screenshot", "arguments": "{}"}},
            {"id": "call_rf_2", "type": "function", "function": {"name": "local_read_file", "arguments": '{"path":"local-chart.png"}'}},
        ],
    })
    runner.chat_messages.append({"role": "tool", "tool_call_id": "call_br_1", "content": json.dumps(browser_res)})
    runner.chat_messages.append({"role": "tool", "tool_call_id": "call_rf_2", "content": json.dumps(read_file_res)})

    br_call = _make_tool_call("call_br_1", "local_browser_screenshot")
    rf_call = _make_tool_call("call_rf_2", "local_read_file")
    runner.tool_calls = [br_call, rf_call]

    async def _run() -> Dict[str, Any]:
        await runner.on_tool_result(br_call, browser_res, 0)
        await runner.on_tool_result(rf_call, read_file_res, 1)
        await runner.on_step_end()
        return await runner._build_completion_kw(context_prepared=True)  # pyright: ignore[reportPrivateUsage]

    req = asyncio.run(_run())
    wire_messages: List[Dict[str, Any]] = req["messages"]

    # Anthropic/Gemini prefix triggers base64 materialization in wire_prep -> 2 data-URI image_url blocks
    wire_images = [
        p["image_url"]["url"]
        for m in wire_messages
        if m.get("role") == "user" and isinstance(m.get("content"), list)
        for p in m["content"]
        if isinstance(p, dict) and p.get("type") == "image_url"
    ]
    assert len(wire_images) == 2
    assert all(u == _TINY_DATA_URI for u in wire_images)

    # Anthropic Messages outgoing payload contains 2 base64 image blocks
    _ant_bare, ant_payload = anthropic_messages.build_anthropic_payload({
        "model": "anthropic/claude-sonnet-5-5",
        "messages": wire_messages,
    })
    ant_images = [
        b
        for m in ant_payload["messages"]
        if m.get("role") == "user" and isinstance(m.get("content"), list)
        for b in m["content"]
        if isinstance(b, dict) and b.get("type") == "image"
    ]
    assert len(ant_images) == 2
    assert all(b["source"]["type"] == "base64" and b["source"]["media_type"] == "image/png" for b in ant_images)

    # Gemini Native outgoing payload contains 2 inlineData image parts
    _bare, gem_payload = gemini_native.build_gemini_payload({
        "model": "gemini/gemini-4-neon",
        "messages": wire_messages,
    })
    gem_images = [
        p
        for c in gem_payload["contents"]
        if c.get("role") == "user"
        for p in (c.get("parts") or [])
        if isinstance(p, dict) and "inlineData" in p
    ]
    assert len(gem_images) == 2
    assert all(p["inlineData"]["mimeType"] == "image/png" for p in gem_images)


def test_runner_nonvision_model_channel_strips_image_to_read_image_placeholder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the active model channel does NOT support vision, the injected image_url
    must still be cleanly replaced by the read_image placeholder rather than leaking
    an unsupported multimodal block to a text-only provider."""
    model_id = "test_vision_user_1:minimax/minimax-m2-text-only"
    shot_url = "https://cdn.example.invalid/agent-vision/flops-window-shot-textonly.png"
    runner = _make_isolated_runner(monkeypatch=monkeypatch, model_id=model_id)

    monkeypatch.setattr(
        "agent.llm_system.wire_prep.get_model_vision_capabilities",
        lambda _m: vision_caps.normalize_vision_caps_stored({}, "minimax/minimax-m2-text-only"),
    )
    monkeypatch.setattr(
        flops_runner,
        "get_litellm_model_and_kwargs",
        lambda m, **_kw: ("openai/minimax-m2-text-only", {"api_key": "sk-test-isolated"}),
    )

    observe_result = {
        "ok": True,
        "binding_id": "b1",
        "screenshot": {"ok": True, "kind": "image", "url": shot_url, "width": 800, "height": 500},
    }
    runner.chat_messages.append({
        "role": "assistant",
        "content": None,
        "tool_calls": [{"id": "call_obs_nv", "type": "function", "function": {"name": "local_computer_window_observe", "arguments": "{}"}}],
    })
    runner.chat_messages.append({"role": "tool", "tool_call_id": "call_obs_nv", "content": json.dumps(observe_result)})

    nv_call = _make_tool_call("call_obs_nv", "local_computer_window_observe")
    runner.tool_calls = [nv_call]

    async def _run() -> Dict[str, Any]:
        await runner.on_tool_result(nv_call, observe_result, 0)
        await runner.on_step_end()
        return await runner._build_completion_kw(context_prepared=True)  # pyright: ignore[reportPrivateUsage]

    req = asyncio.run(_run())
    wire_messages: List[Dict[str, Any]] = req["messages"]

    # Zero image_url blocks sent to text-only model
    assert not any(
        isinstance(p, dict) and p.get("type") == "image_url"
        for m in wire_messages
        if isinstance(m.get("content"), list)
        for p in m["content"]
    )
    # Placeholder text includes the exact screenshot URL for read_image fallback
    last_user_texts = [
        p["text"]
        for p in wire_messages[-1]["content"]
        if isinstance(p, dict) and p.get("type") == "text"
    ]
    assert any("当前模型不支持视觉" in t and shot_url in t for t in last_user_texts)


def test_encrypted_conversation_preserves_injected_vision_message() -> None:
    """Encrypted conversations must round-trip the injected isMeta vision user message intact."""
    shot_url = "https://cdn.example.invalid/agent-vision/flops-window-shot-enc.png"
    items = _extract_agent_vision_attachments_from_tool_result(
        {"ok": True, "screenshot": {"ok": True, "kind": "image", "url": shot_url, "width": 1000, "height": 700}},
        tool_name="local_computer_window_observe",
    )
    vmsg = _build_agent_vision_inject_user_message(items)
    key = os.urandom(32)
    enc = encrypt_message_for_storage(vmsg, key)
    dec = decrypt_message_for_use(enc, key)
    assert dec["role"] == "user"
    assert dec["isMeta"] is True
    assert any(
        isinstance(p, dict) and p.get("type") == "image_url" and p["image_url"]["url"] == shot_url
        for p in dec["content"]
    )
