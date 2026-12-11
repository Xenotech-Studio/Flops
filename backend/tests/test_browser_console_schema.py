import ast
from pathlib import Path

from agent.llm_system.responses_backend import convert_tools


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
