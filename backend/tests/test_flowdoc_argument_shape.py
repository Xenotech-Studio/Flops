"""FlowDoc 参数包装错误的纯本地回归；不导入 server 或调用外部服务。"""
import ast
import asyncio
import copy
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))

from agent.tools.flowdoc.tools import _reject_nested_flowdoc_arguments  # noqa: E402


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
    names = {"_u_doc_edit_as_md", "_u_doc_write_as_md"}
    nodes = [n for n in ast.parse(source.read_text()).body
             if isinstance(n, ast.AsyncFunctionDef) and n.name in names]
    assert len(nodes) == len(names)

    def unexpected_config_access(*args, **kwargs):
        pytest.fail("参数形状错误不应进入认证、Redis或写入流程")

    env = {
        "_reject_nested_flowdoc_arguments": _reject_nested_flowdoc_arguments,
        "_flowdoc_gate_for_adapter": unexpected_config_access,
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
