"""FlowDoc 参数包装错误的纯本地回归；不导入 server 或调用外部服务。"""
import ast
import asyncio
import copy
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))

# Load the real pure helper without importing tool registration/auth startup.
from typing import Any, Dict, Optional, cast  # noqa: E402

_source = Path(__file__).parents[1] / "agent/tools/flowdoc/tools.py"
_function = next(n for n in ast.parse(_source.read_text()).body
                 if isinstance(n, ast.FunctionDef) and n.name == "_reject_nested_flowdoc_arguments")
_scope = dict(json=json, Any=Any, Dict=Dict, Optional=Optional, cast=cast)
exec(compile(ast.Module(body=[_function], type_ignores=[]), str(_source), "exec"), _scope)
_reject_nested_flowdoc_arguments = _scope[_function.name]


@pytest.mark.parametrize("tool_name,inner,expected_fields", [
    ("doc_edit_as_md", {"doc_id": "test-doc", "old_string": "private-old",
                        "new_string": "private-new"}, "doc_id / new_string / old_string 或 prefix+suffix"),
    ("doc_edit_as_md", {"doc_id": "test-doc", "prefix": "private-start",
                        "suffix": "private-end", "new_string": ""}, "prefix+suffix"),
    ("doc_write_as_md", {"doc_id": "test-doc", "markdown": "private-body"}, "doc_id / markdown"),
])
@pytest.mark.parametrize("as_json", [False, True])
def test_nested_arguments_rejected_without_echo_or_unwrap(tool_name, inner, expected_fields, as_json):
    payload = {"arguments": json.dumps(inner) if as_json else inner}
    before = copy.deepcopy(payload)
    result = _reject_nested_flowdoc_arguments(payload, tool_name=tool_name)
    assert result is not None
    assert result["success"] is False
    assert result["error_code"] == "invalid_tool_arguments"
    assert result["stage"] == "argument_validation"
    assert result["received_top_level_keys"] == ["arguments"]
    assert "参数缺失，不是正文锚点没找到" in result["error"]
    assert expected_fields in result["error"]
    assert "放在顶层，不要套 arguments" in result["error"]
    assert "修正参数后重试" in result["error"]
    rendered = json.dumps(result)
    for value in inner.values():
        if value:
            assert value not in rendered
    assert payload == before


@pytest.mark.parametrize("tool_name,payload", [
    ("doc_edit_as_md", {"doc_id": "test-doc", "old_string": "text", "new_string": ""}),
    ("doc_edit_as_md", {"doc_id": "test-doc", "prefix": "start", "suffix": "<<EOF>>", "new_string": "index"}),
    ("doc_write_as_md", {"doc_id": "test-doc", "markdown": ""}),
    ("doc_edit_as_md", {"doc_id": "test-doc", "old_string": "text", "new_string": "", "arguments": {"doc_id": "other"}}),
    ("doc_edit_as_md", {"arguments": "not JSON"}),
    ("doc_edit_as_md", {"arguments": "[]"}),
    ("doc_edit_as_md", {"arguments": None}),
    ("doc_edit_as_md", {"arguments": {"unrelated": "value"}}),
    ("doc_write_as_md", {"arguments": {"unrelated": "value"}}),
    ("unrelated_tool", {"arguments": {"doc_id": "test-doc"}}),
])
def test_other_argument_shapes_are_unchanged(tool_name, payload):
    before = copy.deepcopy(payload)
    assert _reject_nested_flowdoc_arguments(payload, tool_name=tool_name) is None
    assert payload == before


@pytest.fixture(scope="module")
def adapters():
    # 执行真实 adapter 函数体；只提取 AST，避免导入 server 的启动副作用。
    source = Path(__file__).parents[2] / "server.py"
    names = {"_u_doc_edit_as_md", "_u_doc_write_as_md", "_u_show_visual"}
    nodes = [n for n in ast.parse(source.read_text()).body
             if isinstance(n, ast.AsyncFunctionDef) and n.name in names]
    assert len(nodes) == len(names)

    def unexpected_config_access(*args, **kwargs):
        pytest.fail("参数形状错误不应进入认证、Redis或写入流程")

    env = {
        "_reject_nested_flowdoc_arguments": _reject_nested_flowdoc_arguments,
        "_flowdoc_gate_for_adapter": unexpected_config_access,
        "get_tool_handler": unexpected_config_access,
    }
    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    tree = ast.fix_missing_locations(ast.Module(body=[future, *nodes], type_ignores=[]))
    exec(compile(tree, str(source), "exec"), env)
    return env


@pytest.mark.parametrize("tool_name,inner", [
    ("doc_edit_as_md", {"doc_id": "test-doc", "prefix": "start", "suffix": "end", "new_string": ""}),
    ("doc_write_as_md", {"doc_id": "test-doc", "markdown": "private-body"}),
])
@pytest.mark.parametrize("as_json", [False, True])
def test_adapters_return_shape_error_before_side_effects(adapters, tool_name, inner, as_json):
    payload = {"arguments": json.dumps(inner) if as_json else inner}
    result = asyncio.run(adapters["_u_" + tool_name](payload, None))
    assert result["error_code"] == "invalid_tool_arguments"
    assert result["stage"] == "argument_validation"
    assert result["received_top_level_keys"] == ["arguments"]
    assert "不是正文锚点没找到" in result["error"]


@pytest.mark.parametrize("as_json", [False, True])
def test_show_visual_wrapped_arguments_fail_before_handler_or_context(adapters, as_json):
    inner = {"mode": "html", "code": "private-source", "title": "private-title", "visual_id": "vis_private"}
    payload = {"arguments": json.dumps(inner) if as_json else inner}
    before = copy.deepcopy(payload)
    result = asyncio.run(adapters["_u_show_visual"](payload, None))
    assert result["error_code"] == "invalid_tool_arguments"
    assert result["stage"] == "argument_validation"
    assert result["received_top_level_keys"] == ["arguments"]
    assert "顶层参数缺失，不是参数值不对" in result["error"]
    assert "mode / code / title 放在顶层，不要套 arguments" in result["error"]
    assert '{"mode":"svg","code":"<svg/>","title":"示意图"}' in result["error"]
    assert "修正参数后重试" in result["error"]
    for value in ("private-source", "private-title", "vis_private"):
        assert value not in json.dumps(result)
    assert payload == before


@pytest.mark.parametrize("payload", [
    {"mode": "svg", "code": "<svg/>", "title": "test"},
    {"mode": "svg", "arguments": {"mode": "html"}},
    {"arguments": {"unrelated": "value"}},
    {"arguments": "not JSON"}, {"arguments": "[]"}, {"arguments": None},
])
def test_show_visual_other_shapes_continue_to_existing_handler(adapters, monkeypatch, payload):
    from types import SimpleNamespace
    before = copy.deepcopy(payload)
    calls = []
    async def handler(**kwargs):
        calls.append(kwargs)
        return {"existing_handler": True}
    monkeypatch.setitem(adapters, "get_tool_handler", lambda *args: handler)
    assert _reject_nested_flowdoc_arguments(payload, tool_name="show_visual") is None
    result = asyncio.run(adapters["_u_show_visual"](payload, SimpleNamespace(user_id="test-owner")))
    assert result == {"existing_handler": True}
    assert calls == [{"owner_id": "test-owner", **payload}]
    assert payload == before


@pytest.mark.parametrize("field", ["mode", "code", "title", "visual_id"])
def test_show_visual_each_known_field_detects_wrapping(field):
    assert _reject_nested_flowdoc_arguments({"arguments": {field: "private"}}, tool_name="show_visual")["error_code"] == "invalid_tool_arguments"


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
def test_stream_assembly_and_parser_do_not_add_argument_wrapper(wrapped, legacy):
    from types import SimpleNamespace
    from flops_agent.engine.stream import StreamAccumulator
    from flops_agent.entities.contracts import ToolCallStreamChunk
    from flops_agent.tools.schema import parse_tool_arguments
    inner = {"mode": "svg", "code": "<svg/>", "title": "test"}
    payload = {"arguments": json.dumps(inner)} if wrapped else inner
    raw = json.dumps(payload)
    accumulator = StreamAccumulator()
    for index, fragment in enumerate([raw[:11], raw[11:]]):
        if legacy:
            chunk = SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(tool_calls=[
                SimpleNamespace(index=0, id="test", function=SimpleNamespace(name="show_visual" if index == 0 else "", arguments=fragment))
            ]))])
        else:
            chunk = ToolCallStreamChunk(index=0, id="test", name="show_visual" if index == 0 else "", arguments_delta=fragment)
        list(accumulator.feed(chunk))
    call = accumulator.tool_calls()[0]
    assert call.function.arguments == raw
    assert parse_tool_arguments(call.function.arguments).arguments == payload
