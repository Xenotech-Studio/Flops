"""Backend tests for cross-platform Computer Use tool registration, routing, and security gates."""
from __future__ import annotations

import agent.tools as tools_pkg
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


EXPECTED_COMPUTER_USE_TOOLS = {
    "local_computer_screen_info",
    "local_computer_screenshot",
    "local_computer_mouse_move",
    "local_computer_mouse_click",
    "local_computer_mouse_drag",
    "local_computer_mouse_scroll",
    "local_computer_type",
    "local_computer_press_key",
}


def test_computer_use_package_and_tools_registered():
    tools_pkg.init_tool_registry()
    domain_info, prompts = load_domain_info()
    assert "/tools/on_executor/computer_use" in domain_info
    assert "/tools/on_executor/computer_use" in prompts
    assert "computer_use" in domain_info["/tools/on_executor"]["description"]

    assert set(LOCAL_EXECUTOR_TOOLS_BY_DOMAIN["/tools/on_executor/computer_use"]) == EXPECTED_COMPUTER_USE_TOOLS
    assert COMPUTER_USE_TOOL_NAMES == frozenset(EXPECTED_COMPUTER_USE_TOOLS)

    for name in EXPECTED_COMPUTER_USE_TOOLS:
        expected_caps = (
            ["executor.computer_use", "executor.computer_use.v2"]
            if name == "local_computer_mouse_drag"
            else ["executor.computer_use"]
        )
        assert LOCAL_TOOL_CAPABILITY_REQUIREMENTS[name] == expected_caps
        assert DEFAULT_REGISTRY.route_of(name) == ROUTE_EXECUTOR
        assert DEFAULT_REGISTRY.domain_of(name) == "/tools/on_executor/computer_use"


def test_computer_use_visibility_gated_by_capability_and_package_open():
    tools_pkg.init_tool_registry()

    # Without executor.computer_use (e.g. headless CLI / Linux), tools remain hidden even if opened
    cli_executor = [{"device_id": "cli-1", "device_name": "Linux Box", "online": True, "capabilities": ["executor.files.read"]}]
    visible_cli = build_available_tools_for_chat(["/tools/on_executor/computer_use"], cli_executor)
    cli_names = {t["function"]["name"] for t in visible_cli}
    assert cli_names.isdisjoint(EXPECTED_COMPUTER_USE_TOOLS)

    # v1-only Desktop executor MUST NOT see v2-gated local_computer_mouse_drag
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
    assert (EXPECTED_COMPUTER_USE_TOOLS - {"local_computer_mouse_drag"}).issubset(v1_open_names)
    assert "local_computer_mouse_drag" not in v1_open_names

    # v2 Desktop executor sees all Computer Use tools including local_computer_mouse_drag
    desktop_executor = [
        {
            "device_id": "mac-1",
            "device_name": "Steven Mac",
            "online": True,
            "capabilities": ["executor.computer_use", "executor.computer_use.v1", "executor.computer_use.v2"],
        }
    ]
    visible_open = build_available_tools_for_chat(["/tools/on_executor/computer_use"], desktop_executor)
    open_names = {t["function"]["name"] for t in visible_open}
    assert EXPECTED_COMPUTER_USE_TOOLS.issubset(open_names)

    # Backward compatibility: v2 guard fields must remain optional on existing tools
    by_name = {t["function"]["name"]: t["function"] for t in visible_open}
    for name in ("local_computer_mouse_move", "local_computer_mouse_click", "local_computer_mouse_scroll", "local_computer_type", "local_computer_press_key"):
        params = by_name[name]["parameters"]
        assert "expected_frame_generation" in params["properties"]
        assert "expected_foreground_pid" in params["properties"]
        assert "expected_frame_generation" not in params.get("required", [])
        assert "expected_foreground_pid" not in params.get("required", [])
    drag_params = by_name["local_computer_mouse_drag"]["parameters"]
    assert set(drag_params["required"]) == {"from_x", "from_y", "to_x", "to_y"}
    assert "restore_cursor" in drag_params["properties"]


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
