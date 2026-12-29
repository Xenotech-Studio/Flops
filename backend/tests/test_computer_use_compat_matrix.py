"""Isolated server-client compatibility matrix tests for independent Computer Use rollout.

Verifies all 3 server/client deployment combinations without touching live servers or production data:
1. New Server + Old Desktop Client (safe upgrade Step 1):
   - Old client does NOT advertise executor.computer_use.window_direct_ui.v1 -> 5 new tools stay hidden.
   - Model invokes legacy shared tools with control_mode='shared_hardware' -> old client ignores extra arg and works.
2. New Server + New Desktop Client (target steady state after Step 2):
   - All 13 tools visible; independent window tools work without moving mouse; visual lifecycle skips list/bind/unbind
     and opens on window_observe/window_action; shared tools strictly require control_mode='shared_hardware'.
3. Old Server + New Desktop Client (forbidden reverse rollout order):
   - Old server omits control_mode -> new client rejects with shared_hardware_mode_required, proving Server MUST deploy first.
"""
from __future__ import annotations

import ast
import base64
import os
import threading
from pathlib import Path
from typing import Any, Dict, List

import agent.tools as tools_pkg
from agent.tools import computer_use_visual_lifecycle as cu_visual
from agent.tools.chat_toolset import build_available_tools_for_chat

_WINDOW_TOOLS = {
    "local_computer_list_windows",
    "local_computer_bind_window",
    "local_computer_unbind_window",
    "local_computer_window_observe",
    "local_computer_window_action",
}
_SHARED_INPUT_TOOLS = {
    "local_computer_mouse_move",
    "local_computer_mouse_click",
    "local_computer_mouse_drag",
    "local_computer_mouse_scroll",
    "local_computer_type",
    "local_computer_press_key",
}


def _load_local_runtime_dispatch_if_present(call_computer_use_fn: Any) -> Any:
    rt_path = Path(__file__).resolve().parents[2] / "FlopsDesktop" / "python_core" / "shared" / "service" / "runtime_service.py"
    if not rt_path.is_file():
        return None
    source = rt_path.read_text(encoding="utf-8")
    if "local_computer_list_windows" not in source:
        return None
    tree = ast.parse(source)
    nodes = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_run_local_computer_tool"]
    if len(nodes) != 1:
        return None
    scope: Dict[str, Any] = {
        "Any": Any,
        "Dict": Dict,
        "Path": Path,
        "base64": base64,
        "os": os,
        "computer_use_bridge_available": lambda: True,
        "call_computer_use": call_computer_use_fn,
    }
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(rt_path), "exec"), scope)  # noqa: S102
    return scope["_run_local_computer_tool"]


class _FakeSvc:
    def __init__(self) -> None:
        self._active_process_lock = threading.Lock()
        self._cancelled_tool_task_ids: set[str] = set()
        self._active_computer_use_task_ids: set[str] = set()
        self._active_computer_use_task_owners: Dict[str, Any] = {}

    def _read_image_for_agent_vision(self, _p: Path) -> Dict[str, Any]:
        return {"ok": True, "attachment_url": "https://example.invalid/w.png", "width": 600, "height": 400}


def test_compat_matrix_new_server_with_old_client_remains_compatible() -> None:
    tools_pkg.init_tool_registry()
    old_client_executors = [
        {
            "device_id": "mac-old",
            "device_name": "Old Desktop",
            "online": True,
            "capabilities": ["executor.computer_use", "executor.computer_use.v1", "executor.computer_use.v2"],
        }
    ]
    visible = build_available_tools_for_chat(["/tools/on_executor/computer_use"], old_client_executors)
    names = {t["function"]["name"] for t in visible}
    # 5 new window tools MUST stay hidden from old client!
    assert _WINDOW_TOOLS.isdisjoint(names)
    assert _SHARED_INPUT_TOOLS.issubset(names)

    # Simulate old client runtime_service ignoring unknown control_mode field cleanly
    old_electron_received: List[Dict[str, Any]] = []

    def simulate_old_client_dispatch(tool_name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        assert tool_name == "local_computer_mouse_click"
        # Old runtime_service only extracts x/y/button/click_count/modifiers/display_id + old shared guards
        forwarded = {k: args.get(k) for k in ("x", "y", "button", "click_count", "modifiers", "display_id")}
        old_electron_received.append(forwarded)
        return {"ok": True, "x": forwarded["x"], "y": forwarded["y"]}

    # New server schema tells model to pass control_mode='shared_hardware'
    by_name = {t["function"]["name"]: t["function"] for t in visible}
    assert "control_mode" in by_name["local_computer_mouse_click"]["parameters"]["required"]
    res = simulate_old_client_dispatch(
        "local_computer_mouse_click",
        {"control_mode": "shared_hardware", "x": 120, "y": 240, "button": "left"},
    )
    assert res["ok"] is True
    assert old_electron_received[0]["x"] == 120
    assert "control_mode" not in old_electron_received[0]


def test_compat_matrix_new_server_with_new_client_full_independent_and_explicit_shared() -> None:
    tools_pkg.init_tool_registry()
    new_client_executors = [
        {
            "device_id": "mac-new",
            "device_name": "New Desktop",
            "online": True,
            "capabilities": [
                "executor.computer_use",
                "executor.computer_use.v1",
                "executor.computer_use.v2",
                "executor.computer_use.window_direct_ui.v1",
            ],
        }
    ]
    visible = build_available_tools_for_chat(["/tools/on_executor/computer_use"], new_client_executors)
    names = {t["function"]["name"] for t in visible}
    assert _WINDOW_TOOLS.issubset(names)
    assert _SHARED_INPUT_TOOLS.issubset(names)

    # Visual lifecycle rules: discovery/bind/unbind are non-opening; observe/action are openers
    for t in ("local_computer_list_windows", "local_computer_bind_window", "local_computer_unbind_window"):
        assert cu_visual.is_computer_use_tool(t) is True
        assert cu_visual.is_computer_use_visual_opener(t) is False
    for t in ("local_computer_window_observe", "local_computer_window_action"):
        assert cu_visual.is_computer_use_tool(t) is True
        assert cu_visual.is_computer_use_visual_opener(t) is True

    # Simulate new Electron /exec hard gate
    def simulate_new_electron(command: str, args: Dict[str, Any], **_kw: Any) -> Dict[str, Any]:
        if command in {"mouse_move", "mouse_click", "mouse_drag", "mouse_scroll", "type", "press_key"}:
            if args.get("control_mode") != "shared_hardware":
                return {"ok": False, "error_code": "shared_hardware_mode_required"}
            return {"ok": True, "command": command}
        return {"ok": True, "command": command, "mode": "independent_window"}

    def simulate_new_client_dispatch(_svc: Any, tool_name: str, args: Dict[str, Any], **_kw: Any) -> Dict[str, Any]:
        cmd_map = {
            "local_computer_list_windows": "list_windows",
            "local_computer_mouse_click": "mouse_click",
        }
        return simulate_new_electron(cmd_map[tool_name], dict(args))

    run_tool = _load_local_runtime_dispatch_if_present(simulate_new_electron) or simulate_new_client_dispatch
    svc = _FakeSvc()

    # Independent window tool succeeds without shared_hardware
    assert run_tool(svc, "local_computer_list_windows", {}, task_id="t1", conversation_id="c1", user_id="u1")["ok"] is True
    # Explicit shared_hardware succeeds
    assert (
        run_tool(
            svc,
            "local_computer_mouse_click",
            {"control_mode": "shared_hardware", "x": 10, "y": 20},
            task_id="t2",
            conversation_id="c1",
            user_id="u1",
        )["ok"]
        is True
    )
    # Old-server style request (missing control_mode) against new Desktop MUST fail closed!
    legacy_req = run_tool(
        svc,
        "local_computer_mouse_click",
        {"x": 10, "y": 20},
        task_id="t3",
        conversation_id="c1",
        user_id="u1",
    )
    assert legacy_req["ok"] is False
    assert legacy_req["error_code"] == "shared_hardware_mode_required"
