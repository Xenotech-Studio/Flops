"""Backend tests for cross-platform Computer Use tool registration, routing, and security gates."""
from __future__ import annotations

import server  # noqa: F401 -- initialize once, including unified handlers
from agent.tools.chat_toolset import build_available_tools_for_chat
from agent.tools.executor_sharing import SHARED_BLOCKED_CAPABILITY_PREFIXES, compose_shared_id
from agent.tools.executor_target import computer_use_device_required_refusal
from agent.tools.packages import load_domain_info
from agent.tools.tool_defs import (
    COMPUTER_USE_TOOL_NAMES,
    LOCAL_EXECUTOR_TOOLS_BY_DOMAIN,
    LOCAL_TOOL_CAPABILITY_REQUIREMENTS,
)
from flops_agent.tools import DEFAULT_REGISTRY, ROUTE_EXECUTOR


EXPECTED_WINDOW_DIRECT_UI_TOOLS = {
    "local_computer_list_windows",
    "local_computer_bind_window",
    "local_computer_unbind_window",
    "local_computer_window_observe",
    "local_computer_window_action",
}

EXPECTED_SHARED_HARDWARE_INPUT_TOOLS = {
    "local_computer_mouse_move",
    "local_computer_mouse_click",
    "local_computer_mouse_drag",
    "local_computer_mouse_scroll",
    "local_computer_type",
    "local_computer_press_key",
}

EXPECTED_LEGACY_COMPUTER_USE_TOOLS = {
    "local_computer_screen_info",
    "local_computer_screenshot",
    *EXPECTED_SHARED_HARDWARE_INPUT_TOOLS,
}

EXPECTED_COMPUTER_USE_TOOLS = EXPECTED_LEGACY_COMPUTER_USE_TOOLS | EXPECTED_WINDOW_DIRECT_UI_TOOLS


def test_computer_use_package_and_tools_registered():
    domain_info, prompts = load_domain_info()
    assert "/tools/on_executor/computer_use" in domain_info
    assert "/tools/on_executor/computer_use" in prompts
    assert "computer_use" in domain_info["/tools/on_executor"]["description"]

    assert set(LOCAL_EXECUTOR_TOOLS_BY_DOMAIN["/tools/on_executor/computer_use"]) == EXPECTED_COMPUTER_USE_TOOLS
    assert COMPUTER_USE_TOOL_NAMES == frozenset(EXPECTED_COMPUTER_USE_TOOLS)

    for name in EXPECTED_COMPUTER_USE_TOOLS:
        if name == "local_computer_mouse_drag":
            expected_caps = ["executor.computer_use", "executor.computer_use.v2"]
        elif name in EXPECTED_WINDOW_DIRECT_UI_TOOLS:
            expected_caps = ["executor.computer_use", "executor.computer_use.window_direct_ui.v1"]
        else:
            expected_caps = ["executor.computer_use"]
        assert LOCAL_TOOL_CAPABILITY_REQUIREMENTS[name] == expected_caps
        assert DEFAULT_REGISTRY.route_of(name) == ROUTE_EXECUTOR
        assert DEFAULT_REGISTRY.domain_of(name) == "/tools/on_executor/computer_use"


def test_computer_use_visibility_gated_by_capability_and_package_open():

    # Without executor.computer_use (e.g. headless CLI / Linux), tools remain hidden even if opened
    cli_executor = [{"device_id": "cli-1", "device_name": "Linux Box", "online": True, "capabilities": ["executor.files.read"]}]
    visible_cli = build_available_tools_for_chat(["/tools/on_executor/computer_use"], cli_executor)
    cli_names = {t["function"]["name"] for t in visible_cli}
    assert cli_names.isdisjoint(EXPECTED_COMPUTER_USE_TOOLS)

    # v1-only Desktop executor MUST NOT see v2-gated drag or window_direct_ui tools
    v1_executor = [
        {
            "device_id": "mac-v1",
            "device_name": "Legacy Mac",
            "online": True,
            "capabilities": ["executor.computer_use", "executor.computer_use.v1"],
        }
    ]
    visible_closed = build_available_tools_for_chat([], v1_executor)
    assert {t["function"]["name"] for t in visible_closed}.isdisjoint(EXPECTED_COMPUTER_USE_TOOLS)

    visible_v1_open = build_available_tools_for_chat(["/tools/on_executor/computer_use"], v1_executor)
    v1_open_names = {t["function"]["name"] for t in visible_v1_open}
    assert (EXPECTED_LEGACY_COMPUTER_USE_TOOLS - {"local_computer_mouse_drag"}).issubset(v1_open_names)
    assert "local_computer_mouse_drag" not in v1_open_names
    assert EXPECTED_WINDOW_DIRECT_UI_TOOLS.isdisjoint(v1_open_names)

    # v2-only Desktop executor sees drag, still hides window_direct_ui until advertised
    v2_executor = [
        {
            "device_id": "win-v2",
            "device_name": "Windows Box",
            "online": True,
            "capabilities": ["executor.computer_use", "executor.computer_use.v1", "executor.computer_use.v2"],
        }
    ]
    visible_v2_open = build_available_tools_for_chat(["/tools/on_executor/computer_use"], v2_executor)
    v2_open_names = {t["function"]["name"] for t in visible_v2_open}
    assert EXPECTED_LEGACY_COMPUTER_USE_TOOLS.issubset(v2_open_names)
    assert EXPECTED_WINDOW_DIRECT_UI_TOOLS.isdisjoint(v2_open_names)

    # Full Mac Desktop executor advertising window_direct_ui.v1 sees all 13 Computer Use tools
    desktop_executor = [
        {
            "device_id": "mac-1",
            "device_name": "Steven Mac",
            "online": True,
            "capabilities": [
                "executor.computer_use",
                "executor.computer_use.v1",
                "executor.computer_use.v2",
                "executor.computer_use.window_direct_ui.v1",
            ],
        }
    ]
    visible_open = build_available_tools_for_chat(["/tools/on_executor/computer_use"], desktop_executor)
    open_names = {t["function"]["name"] for t in visible_open}
    assert EXPECTED_COMPUTER_USE_TOOLS.issubset(open_names)

    # All 6 shared-hardware input tools MUST require explicit control_mode='shared_hardware' (NO silent fallback!)
    by_name = {t["function"]["name"]: t["function"] for t in visible_open}
    for name in EXPECTED_SHARED_HARDWARE_INPUT_TOOLS:
        params = by_name[name]["parameters"]
        assert "control_mode" in params["properties"]
        assert params["properties"]["control_mode"]["enum"] == ["shared_hardware"]
        assert "control_mode" in params.get("required", [])
        assert "expected_frame_generation" in params["properties"]
        assert "expected_foreground_pid" in params["properties"]
        assert "expected_frame_generation" not in params.get("required", [])
        assert "expected_foreground_pid" not in params.get("required", [])
    drag_params = by_name["local_computer_mouse_drag"]["parameters"]
    assert set(drag_params["required"]) == {"control_mode", "from_x", "from_y", "to_x", "to_y"}
    assert "restore_cursor" in drag_params["properties"]

    # Independent window action schema supports window-local coordinate click/drag, keyboard type/press_key, and AX semantic actions
    act_params = by_name["local_computer_window_action"]["parameters"]
    assert set(act_params["required"]) == {"binding_id", "expected_session_frame_generation", "action"}
    act_enum = act_params["properties"].get("action", {}).get("enum", [])
    assert {"press", "set_checkbox", "set_value", "click", "double_click", "right_click", "drag", "type", "press_key"}.issubset(set(act_enum))
    for prop in (
        "element_ref", "x", "y", "from_x", "from_y", "to_x", "to_y", "duration_ms", "steps", "text", "key", "modifiers",
        "observe_after_ms", "observe_include_screenshot", "observe_include_ui_tree",
    ):
        assert prop in act_params["properties"]
    assert act_params["properties"]["observe_after_ms"]["default"] == 500
    assert act_params["properties"]["observe_after_ms"]["minimum"] == 0
    assert act_params["properties"]["observe_after_ms"]["maximum"] == 5000
    assert "observe_after_ms" not in act_params.get("required", [])
    assert "shared_hardware" not in act_enum
    assert "被动看一眼" in by_name["local_computer_window_action"]["description"]
    assert "不自动断言业务成功" in by_name["local_computer_window_action"]["description"]
    assert "不可替代" in by_name["local_computer_window_observe"]["description"]

    # Post-action screenshot returned by local_computer_window_action MUST inject into Agent vision channel!
    from agent.conversation_system.message_normalize import (  # noqa: PLC0415
        _extract_agent_vision_attachments_from_tool_result,  # pyright: ignore[reportPrivateUsage]
    )

    vision_items = _extract_agent_vision_attachments_from_tool_result(
        {
            "ok": True,
            "dispatched": True,
            "binding_id": "b1",
            "post_observe": {"ok": True, "status": "observed", "delay_ms": 500},
            "screenshot": {
                "ok": True,
                "kind": "image",
                "url": "https://example.invalid/post-action-glance.png",
                "width": 1200,
                "height": 800,
            },
        },
        tool_name="local_computer_window_action",
    )
    assert len(vision_items) == 1
    assert vision_items[0]["url"] == "https://example.invalid/post-action-glance.png"
    assert vision_items[0]["width"] == 1200

    # Window observe exposes binding-scoped human collaboration controls (neutral nullable/none + no forced binary choice!)
    obs_params = by_name["local_computer_window_observe"]["parameters"]
    collab_schema = obs_params["properties"]["collaboration_decision"]
    assert collab_schema["type"] == ["string", "null"]
    assert collab_schema["enum"] == ["none", "allow_for_binding", "keep_paused", None]
    assert collab_schema["default"] is None
    assert obs_params["properties"]["wait_for_human_release"]["type"] == "boolean"
    assert obs_params["properties"]["wait_timeout_ms"]["type"] == "integer"
    assert "collaboration_decision" not in obs_params.get("required", [])

    # Multi-provider schema conversion: OpenAI Responses / Codex / Xingchi, Gemini native, Anthropic Messages
    from agent.llm_system.anthropic_messages import build_anthropic_payload  # noqa: PLC0415
    from agent.llm_system.gemini_native import sanitize_gemini_schema  # noqa: PLC0415
    from agent.llm_system.responses_backend import convert_tools  # noqa: PLC0415

    obs_tool = next(t for t in visible_open if t["function"]["name"] == "local_computer_window_observe")

    resp_tool = convert_tools([obs_tool])[0]
    resp_collab = resp_tool["parameters"]["properties"]["collaboration_decision"]
    assert resp_collab["type"] == ["string", "null"]
    assert resp_collab["enum"] == ["none", "allow_for_binding", "keep_paused", None]
    assert resp_collab["default"] is None
    assert "collaboration_decision" not in resp_tool["parameters"].get("required", [])

    gem_params = sanitize_gemini_schema(obs_tool["function"]["parameters"])
    gem_collab = gem_params["properties"]["collaboration_decision"]
    assert gem_collab["type"] == "string"
    assert gem_collab["nullable"] is True
    assert gem_collab["enum"] == ["none", "allow_for_binding", "keep_paused"]
    assert "default" not in gem_collab
    assert "collaboration_decision" not in gem_params.get("required", [])

    _anth_model, anth_req = build_anthropic_payload(
        {
            "model": "anthropic/claude-sonnet-4-5",
            "messages": [{"role": "user", "content": "check"}],
            "tools": [obs_tool],
        },
    )
    anth_collab = anth_req["tools"][0]["input_schema"]["properties"]["collaboration_decision"]
    assert anth_collab["type"] == ["string", "null"]
    assert anth_collab["enum"] == ["none", "allow_for_binding", "keep_paused", None]
    assert anth_collab["default"] is None
    assert "collaboration_decision" not in anth_req["tools"][0]["input_schema"].get("required", [])

    # Backend dispatch normalizer drops neutral fillers while preserving invalid values for fail-closed validation
    from agent.tools.tool_routing import normalize_local_computer_window_observe_arguments  # noqa: PLC0415

    assert normalize_local_computer_window_observe_arguments({"binding_id": "b1", "device_id": "d1"}) == {
        "binding_id": "b1", "device_id": "d1",
    }
    for neutral in (None, "", "   ", "none", " none "):
        assert normalize_local_computer_window_observe_arguments({
            "binding_id": "b1", "device_id": "d1", "collaboration_decision": neutral,
        }) == {"binding_id": "b1", "device_id": "d1"}
    assert normalize_local_computer_window_observe_arguments({
        "binding_id": "b1", "collaboration_decision": " allow_for_binding ",
    })["collaboration_decision"] == "allow_for_binding"
    assert normalize_local_computer_window_observe_arguments({
        "binding_id": "b1", "collaboration_decision": "keep_paused",
    })["collaboration_decision"] == "keep_paused"
    for invalid in ("forever_ignore_human", 123, True, {"decision": "keep_paused"}):
        assert normalize_local_computer_window_observe_arguments({
            "binding_id": "b1", "collaboration_decision": invalid,
        })["collaboration_decision"] == invalid

    # Meta doc enforces ask_user_question choice, binding-scoped collaboration, passive glance boundary, and no blind retry
    from agent.tools.on_executor.meta import PACKAGES  # noqa: PLC0415

    cu_meta = next(m for m in PACKAGES if m["path"] == "/tools/on_executor/computer_use")
    doc = cu_meta["system_prompt"]
    assert "ask_user_question" in doc
    assert "allow_for_binding" in doc
    assert "paused_for_human" in doc
    assert "focus_stolen_by_target" in doc
    assert "禁止盲目重放" in doc
    assert "交互后被动看一眼" in doc
    assert "observe_after_ms" in doc


def test_computer_use_requires_explicit_device_id_and_blocks_shared_devices():
    refusal = computer_use_device_required_refusal(
        function_name="local_computer_screenshot",
        online_executors=[
            {"device_id": "mac-1", "device_name": "Steven Mac", "online": True, "capabilities": ["executor.computer_use"]},
            {"device_id": "srv-1", "device_name": "Linux Server", "online": True, "capabilities": ["executor.files.read"]},
        ],
    )
    assert refusal["success"] is False
    assert refusal["error_code"] == "computer_use_device_id_required"
    assert refusal["requires_device_id"] is True
    assert [c["device_id"] for c in refusal["computer_use_executors"]] == ["mac-1"]

    assert "executor.computer_use" in SHARED_BLOCKED_CAPABILITY_PREFIXES

    import server  # noqa: PLC0415

    shared_id = compose_shared_id("owner_u1", "mac-1")
    msg = server._shared_computer_use_refusal("grantee_u2", shared_id, "local_computer_screenshot")  # pyright: ignore[reportPrivateUsage]
    assert msg is not None and "Computer Use" in msg
    assert server._shared_computer_use_refusal("owner_u1", "mac-1", "local_computer_screenshot") is None  # pyright: ignore[reportPrivateUsage]
