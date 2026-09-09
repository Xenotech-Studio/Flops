"""工具形态的归一：可调用对象 → OpenAI 工具 schema；调用对象 / 返回值 → 落进历史的字典与字符串。"""
from __future__ import annotations

import inspect
import json
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Tuple, cast


def normalize_tools(tools: List[Any]) -> Tuple[List[Dict[str, Any]], Dict[str, Callable[..., Any]]]:
    """Split ``tools`` into (LLM schemas, name→callable map).

    Each item may be a bare callable (schema derived from its signature) or a
    dict: a raw OpenAI tool schema, or ``{"schema": <schema>, "fn": <callable>}``.
    """
    schemas: List[Dict[str, Any]] = []
    fn_map: Dict[str, Callable[..., Any]] = {}
    for t in tools:
        if callable(t):
            name = getattr(t, "__name__", None) or "tool"
            schemas.append(schema_from_callable(t, name))
            fn_map[name] = t
        elif isinstance(t, dict):
            t_dict = cast(Dict[str, Any], t)
            schema = cast(Dict[str, Any], t_dict.get("schema") or t_dict)
            schemas.append(schema)
            fn = t_dict.get("fn")
            name = (cast(Dict[str, Any], schema.get("function") or {}).get("name")
                    if isinstance(schema, dict) else None) or getattr(fn, "__name__", None)  # pyright: ignore[reportUnnecessaryIsInstance] —— cast 只是断言，防 schema 字段实际非 dict
            if fn is not None and name:
                fn_map[name] = fn
    return schemas, fn_map


def schema_from_callable(fn: Callable[..., Any], name: str) -> Dict[str, Any]:
    """Minimal OpenAI tool schema from a callable's signature (params as strings)."""
    props: Dict[str, Any] = {}
    required: List[str] = []
    try:
        sig = inspect.signature(fn)
        for pname, p in sig.parameters.items():
            if p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
                continue
            props[pname] = {"type": "string"}
            if p.default is inspect.Parameter.empty:
                required.append(pname)
    except (ValueError, TypeError):
        pass
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": (inspect.getdoc(fn) or "").strip(),
            "parameters": {"type": "object", "properties": props, "required": required},
        },
    }


def tool_call_from_dict(d: Dict[str, Any]) -> Any:
    """历史里的 OpenAI tool_call 字典 → 循环内用的调用对象（``.id`` / ``.function.name`` /
    ``.function.arguments``）。``tool_call_to_openai`` 的反向：续派时把尾条 assistant 的
    tool_calls 重新变成可派发的调用。"""
    fn_raw = d.get("function")
    fn: Dict[str, Any] = cast(Dict[str, Any], fn_raw) if isinstance(fn_raw, dict) else {}
    args = fn.get("arguments")
    if not isinstance(args, str):
        args = json.dumps(args, ensure_ascii=False) if args else "{}"
    return SimpleNamespace(
        id=d.get("id"),
        type=d.get("type") or "function",
        function=SimpleNamespace(name=str(fn.get("name") or ""), arguments=args),
    )


def tool_call_to_openai(tc: Any) -> Dict[str, Any]:
    """流累积出的调用对象 → 写进 assistant 消息的 OpenAI tool_call 字典。"""
    return {
        "id": getattr(tc, "id", None),
        "type": "function",
        "function": {"name": tc.function.name, "arguments": tc.function.arguments},
    }


def result_to_content(result: Any) -> str:
    """工具返回值 → tool 消息的 content（字符串原样，其余 JSON 序列化）。"""
    if isinstance(result, str):
        return result
    try:
        return json.dumps(result, ensure_ascii=False)
    except Exception:
        return str(result)


__all__ = ["normalize_tools", "schema_from_callable", "tool_call_from_dict", "tool_call_to_openai", "result_to_content"]
