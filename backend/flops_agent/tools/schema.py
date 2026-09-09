"""工具形态的归一：可调用对象 → OpenAI 工具 schema；调用对象 / 返回值 → 落进历史的字典与字符串。"""
from __future__ import annotations

import inspect
import json
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Tuple, cast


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




# ── 工具参数：解析 + 修复 ────────────────────────────────────────────────────
#
# 模型吐回的 ``function.arguments`` 是一串它自己拼的 JSON，**不保证合法**。裸
# ``json.loads`` 失败就当空参数，会把两类完全不同的故障混成一种：流式被截断（半截
# JSON）与语法非法（值没加引号）。前者该重试，后者该把原文回告模型让它重来 —— 分不清
# 就只能一律沉默失败。所以解析要连同「为什么失败」一起给出。

#: :func:`parse_tool_arguments` 的失败分类。
FAIL_NOT_OBJECT = "not_object"    # 合法 JSON，但不是对象（模型给了数组 / 裸标量）
FAIL_INVALID_JSON = "invalid_json"  # 括号配平但语法非法 —— 内容坏了，不是传输坏了
FAIL_TRUNCATED = "truncated"      # 括号不配平 —— 尾部残缺，典型是流式中断 / idle timeout


@dataclass
class ParsedArguments:
    """一次工具参数解析的结果。``ok`` 为假时 ``arguments`` 是空字典。"""

    arguments: Dict[str, Any]
    ok: bool = True
    #: 失败分类（``FAIL_*`` 之一）；成功为空串。
    fail_kind: str = ""
    #: 解析器的原始报错文本，给日志与回告模型用；成功为空串。
    error: str = ""
    #: 是否靠 :func:`repair_unquoted_json_values` 救回来的（成功但原文非法）。
    repaired: bool = False


def parse_tool_arguments(raw: Any) -> ParsedArguments:
    """``function.arguments`` → 参数字典，附带失败分类。

    已经是字典的原样收下（有的 provider 直接给对象）。字符串先直解，失败则试一次
    「裸值补引号」修复（见 :func:`repair_unquoted_json_values`）；仍不行则按括号是否
    配平区分 ``truncated`` 与 ``invalid_json``。空串 / None 视作空参数且**成功** ——
    无参工具本来就发空串。
    """
    if isinstance(raw, dict):
        return ParsedArguments(dict(cast(Dict[str, Any], raw)))
    if raw is None:
        return ParsedArguments({})
    if not isinstance(raw, str):
        return ParsedArguments({}, ok=False, fail_kind=FAIL_NOT_OBJECT, error=f"arguments is {type(raw).__name__}")
    text = raw.strip()
    if not text:
        return ParsedArguments({})
    try:
        obj: Any = json.loads(text)
    except Exception as exc:
        repaired = repair_unquoted_json_values(text)
        if repaired is not None:
            try:
                fixed: Any = json.loads(repaired)
            except Exception:
                fixed = None
            if isinstance(fixed, dict):
                return ParsedArguments(cast(Dict[str, Any], fixed), error=str(exc), repaired=True)
        kind = FAIL_INVALID_JSON if json_brackets_balanced(text) else FAIL_TRUNCATED
        return ParsedArguments({}, ok=False, fail_kind=kind, error=str(exc))
    if not isinstance(obj, dict):
        return ParsedArguments({}, ok=False, fail_kind=FAIL_NOT_OBJECT, error="arguments is not a JSON object")
    return ParsedArguments(cast(Dict[str, Any], obj))


def json_brackets_balanced(s: str) -> bool:
    """粗判 JSON 串的 ``{}`` / ``[]`` 是否配平（忽略字符串字面量内部的括号）。

    配平 => 结构完整，多半不是「传输被截断」而是语法非法（如某字段值缺引号）；
    不配平 => 尾部残缺，典型是流式响应被中断 / idle timeout 收到半截。
    """
    depth = 0
    in_str = False
    esc = False
    for ch in s:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            depth += 1
        elif ch in "}]":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0 and not in_str


def repair_unquoted_json_values(s: str) -> Optional[str]:
    """容错修复：给对象里「冒号后未加引号的裸字符串值」补上引号后重试解析。

    典型畸形（某些模型在 CJK + 全角标点混排时偶发）::

        {"a": ["x"], "search_goal": 全面调研…信息, "search_mode": "y"}

    其中 ``search_goal`` 的值裸奔无引号。逐字符扫描，遇到对象层的 ``:`` 后若下一个
    非空白字符不是合法 JSON 值起始（``"`` ``{`` ``[`` ``-`` 数字 ``t``/``f``/``n``），
    就把该值一路读到同层的下一个 ``,`` / ``}`` / ``]``，去掉首尾空白后整体用引号包起来
    （转义内部 ``"`` 与反斜杠）。修复后能解析成对象才返回修复串，否则返回 None。
    """
    if not s or ":" not in s:
        return None
    out: List[str] = []
    i = 0
    n = len(s)
    in_str = False
    esc = False
    repaired = False
    value_start = set('"{[-0123456789tfn')
    while i < n:
        ch = s[i]
        if in_str:
            out.append(ch)
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch != ":":
            out.append(ch)
            i += 1
            continue
        # 命中对象层的冒号：向后跳过空白，看值的起始字符
        out.append(ch)
        i += 1
        j = i
        while j < n and s[j] in " \t\r\n":
            out.append(s[j])
            j += 1
        if j >= n:
            i = j
            break
        if s[j] in value_start:
            i = j                       # 合法值起始，原样交给下一轮扫描
            continue
        # 裸值：读到同层的 , / } / ]（此处裸值本就无引号，不必判字符串内部）
        k = j
        while k < n and s[k] not in ",}]":
            k += 1
        bare = s[j:k].rstrip()
        trailing_ws = s[j + len(bare):k]        # 被 rstrip 掉的尾随空白，补回以保持位置
        escaped = bare.replace("\\", "\\\\").replace('"', '\\"')
        # 裸值内部可能有裸控制字符，转义掉，避免修完仍非法
        escaped = escaped.replace("\r", "\\r").replace("\n", "\\n").replace("\t", "\\t")
        out.append('"' + escaped + '"' + trailing_ws)
        repaired = True
        i = k
    if not repaired:
        return None
    candidate = "".join(out)
    try:
        obj: Any = json.loads(candidate)
    except Exception:
        return None
    return candidate if isinstance(obj, dict) else None


__all__ = [
    "normalize_tools", "schema_from_callable", "tool_call_from_dict", "tool_call_to_openai",
    "result_to_content", "ParsedArguments", "parse_tool_arguments", "json_brackets_balanced",
    "repair_unquoted_json_values", "FAIL_NOT_OBJECT", "FAIL_INVALID_JSON", "FAIL_TRUNCATED",
]
