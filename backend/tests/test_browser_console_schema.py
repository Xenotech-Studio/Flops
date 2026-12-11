import ast
from pathlib import Path

from agent.llm_system.responses_backend import convert_tools
from agent.tools.tool_routing import normalize_local_browser_console_arguments


ROOT = Path(__file__).resolve().parents[2]


def _console_tool():
    tree = ast.parse((ROOT / "backend/agent/tools/tool_defs.py").read_text(encoding="utf-8"))
    return next(ast.literal_eval(node) for node in ast.walk(tree)
                if isinstance(node, ast.Dict) and any(
                    isinstance(key, ast.Constant) and key.value == "name"
                    and isinstance(value, ast.Constant) and value.value == "local_browser_console"
                    for key, value in zip(node.keys, node.values)))


def test_console_optional_fields_remain_nullable_on_responses_wire():
    source = _console_tool()
    converted = convert_tools([source])[0]
    params = converted["parameters"]
    assert params["required"] == []
    for field in ("window_id", "levels", "since_seq", "limit", "document_scope", "document_seq", "device_id"):
        assert "null" in params["properties"][field]["type"]
    assert params["properties"]["document_scope"]["enum"][-1] is None


def test_console_gateway_fillers_are_removed_before_executor_dispatch():
    fillers = {
        "window_id": "win-one", "device_id": "dev-one", "levels": [], "since_seq": 0,
        "limit": 1, "document_scope": "all", "document_seq": 0,
    }
    assert normalize_local_browser_console_arguments({"action": "clear", **fillers}) == {
        "action": "clear", "window_id": "win-one", "device_id": "dev-one",
    }
    assert normalize_local_browser_console_arguments({
        "action": "query", **fillers, "document_scope": "current",
    }) == {
        "action": "query", "window_id": "win-one", "device_id": "dev-one",
        "since_seq": 0, "limit": 1, "document_scope": "current",
    }
    assert normalize_local_browser_console_arguments({
        "action": "query", **fillers, "document_scope": "specified", "document_seq": 3,
    })["document_seq"] == 3
