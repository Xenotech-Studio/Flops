"""工具参数解析归框架：合法 / 可修 / 截断 / 非法 / 非对象五种下场都要分得清。"""
import json
import os
import sys
from types import SimpleNamespace as SN

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from flops_agent.tools.schema import (  # noqa: E402
    FAIL_INVALID_JSON, FAIL_NOT_OBJECT, FAIL_TRUNCATED,
    json_brackets_balanced, parse_tool_arguments, repair_unquoted_json_values,
)


def test_good_arguments_pass_through():
    for raw, want in (
        ('{"a": 1, "b": "x"}', {"a": 1, "b": "x"}),
        ("{}", {}),
        ("", {}),            # 无参工具发空串，是成功不是失败
        ("   ", {}),
        (None, {}),
        ({"already": "dict"}, {"already": "dict"}),   # 有的 provider 直接给对象
    ):
        p = parse_tool_arguments(raw)
        assert p.ok and p.arguments == want and p.fail_kind == "" and not p.repaired, raw
    # 收下的字典是副本，改它不该回写调用方
    src = {"a": 1}
    parse_tool_arguments(src).arguments["a"] = 2
    assert src == {"a": 1}
    print("test_good_arguments_pass_through OK")


def test_unquoted_bare_value_is_repaired():
    """CJK 混排时模型偶发的畸形：冒号后的值裸奔无引号。修好算成功，但留下原始报错。"""
    raw = '{"q": ["x"], "search_goal": 全面调研…信息, "mode": "y"}'
    p = parse_tool_arguments(raw)
    assert p.ok and p.repaired
    assert p.arguments == {"q": ["x"], "search_goal": "全面调研…信息", "mode": "y"}
    assert p.error and p.fail_kind == ""
    # 裸值里的换行与引号要转义掉，修完仍是合法 JSON
    fixed = repair_unquoted_json_values('{"a": 他说"好"\n继续, "b": 1}')
    assert fixed is not None and json.loads(fixed)["a"] == '他说"好"\n继续'
    # 没有裸值可修 → None，不假装修过
    assert repair_unquoted_json_values('{"a": "b"}') is None
    assert repair_unquoted_json_values("") is None
    print("test_unquoted_bare_value_is_repaired OK")


def test_failure_kinds_are_distinguished():
    """截断与语法非法必须分开：前者值得重发，后者要让模型改写法。"""
    truncated = parse_tool_arguments('{"command": "ls -la')
    assert not truncated.ok and truncated.fail_kind == FAIL_TRUNCATED and truncated.arguments == {}
    invalid = parse_tool_arguments('{"a" 1}')
    assert not invalid.ok and invalid.fail_kind == FAIL_INVALID_JSON and invalid.error
    not_object = parse_tool_arguments("[1, 2]")
    assert not not_object.ok and not_object.fail_kind == FAIL_NOT_OBJECT
    assert parse_tool_arguments("42").fail_kind == FAIL_NOT_OBJECT
    # 括号配平判定忽略字符串字面量里的括号
    assert json_brackets_balanced('{"a": "}{"}') and not json_brackets_balanced('{"a": [1}')
    assert not json_brackets_balanced('{"a": "unclosed')
    print("test_failure_kinds_are_distinguished OK")


def test_default_executor_reports_bad_arguments_instead_of_running_empty():
    """坏参数不静默成空字典 —— 空参数会让工具按「没给」的语义跑，比报错危险。"""
    import asyncio

    from flops_agent import ToolContext, ToolRegistry
    from flops_agent.seams.executor import DefaultToolExecutor

    seen = []

    async def echo(arguments, ctx):
        seen.append(arguments)
        return {"ok": True, "got": arguments}

    reg = ToolRegistry()
    reg.register_tool("/tools", "echo", {"type": "function", "function": {"name": "echo", "description": "e", "parameters": {"type": "object", "properties": {}}}})
    reg.register_unified_handler("/tools", "echo", echo)

    def ctx():
        return ToolContext(user_id="u", conversation_id="c", function_name="echo", tool_domains=["/tools"], registry=reg)

    ex = DefaultToolExecutor()
    good = asyncio.run(ex.execute(SN(function=SN(name="echo", arguments='{"a": 1}')), ctx()))
    assert good.ok and good.value == {"ok": True, "got": {"a": 1}} and seen == [{"a": 1}]

    bad = asyncio.run(ex.execute(SN(function=SN(name="echo", arguments='{"a": ')), ctx()))
    assert not bad.ok
    assert bad.value["success"] is False and bad.value["arguments_fail_kind"] == FAIL_TRUNCATED
    assert len(seen) == 1, "坏参数不该跑到 handler"
    print("test_default_executor_reports_bad_arguments_instead_of_running_empty OK")


if __name__ == "__main__":
    test_good_arguments_pass_through()
    test_unquoted_bare_value_is_repaired()
    test_failure_kinds_are_distinguished()
    test_default_executor_reports_bad_arguments_instead_of_running_empty()
