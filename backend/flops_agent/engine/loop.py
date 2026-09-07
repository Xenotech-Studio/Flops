"""Kernel agent loop.

``run()`` — a complete, zero-injection agent loop.  A third-party developer
wires nothing:

      loop = AgentLoop(messages=[...], tools=[get_weather, search], llm=provider)
      async for event in loop.run():
          print(event)

  and gets a working agent: LLM call → structured chunk parsing → tool dispatch
  → result writeback → continue until the model stops requesting tools.  It
  yields ``flops_agent.events`` objects; ``tools`` are plain Python callables
  (or OpenAI tool-schema dicts); ``llm`` is any ``LLMStreamClient``.

  Product middleware plugs in without touching the loop: pass ``hooks``
  (``AgentHooks`` — before_tool / after_tool) and/or an ``executor``
  (``ToolExecutor``).  With the defaults (``NoOpHooks`` + a callable executor)
  the loop is a plain agent; that is the whole point of the seam.

Extracted from server.py chat_v2 generate_response().
"""
from __future__ import annotations

import inspect
import json
import logging
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Tuple, cast

from flops_agent.entities import events as _ev

logger = logging.getLogger(__name__)

# Sentinel closing a tool's streaming queue (executor finished / errored).
_STREAM_END = object()


# （AgentLoop 已退役 —— 2026-07-23 对齐审计 A2：生产是 FlopsRunner.run_step
#   （其移植版），steward 走 Runner 基循环，runtime.ask 走 start()。本模块只剩
#   流累积 / 工具归一 / 可调用执行器等共用件。）


class _StreamAccumulator:  # pyright: ignore[reportUnusedClass] —— 供 runner.py 跨文件 import
    """Turns an OpenAI/LiteLLM chunk stream into events + assembled state.

    ``feed(chunk)`` yields ``TextDelta`` / ``ReasoningDelta`` / ``ToolCallStarted``
    / ``ToolCallArgsDelta`` as fragments arrive, accumulating full text,
    reasoning, and per-index tool calls.
    """

    def __init__(self) -> None:
        self.text = ""
        self.reasoning = ""
        self._tc: Dict[int, Dict[str, Any]] = {}
        self._named: set[int] = set()

    def feed(self, chunk: Any):
        choices = getattr(chunk, "choices", None)
        if not choices:
            return
        delta = getattr(choices[0], "delta", None)
        if delta is None:
            return

        content = getattr(delta, "content", None)
        if content:
            self.text += content
            yield _ev.TextDelta(content)

        reasoning = getattr(delta, "reasoning_content", None)
        if reasoning:
            self.reasoning += reasoning
            yield _ev.ReasoningDelta(reasoning, phase="delta")

        tcs = getattr(delta, "tool_calls", None)
        if not tcs:
            return
        for tc in tcs:
            idx = getattr(tc, "index", None) or 0
            slot = self._tc.setdefault(
                idx, {"id": None, "type": "function", "name": "", "arguments": ""}
            )
            if getattr(tc, "id", None):
                slot["id"] = tc.id
            fn = getattr(tc, "function", None)
            if fn is None:
                continue
            name = getattr(fn, "name", None)
            if name:
                slot["name"] += name
                if idx not in self._named:
                    self._named.add(idx)
                    yield _ev.ToolCallStarted(idx, slot["name"])
            args = getattr(fn, "arguments", None)
            if args:
                slot["arguments"] += args
                yield _ev.ToolCallArgsDelta(idx, args)

    def tool_calls(self) -> List[Any]:
        return [
            SimpleNamespace(
                id=slot["id"],
                type=slot["type"],
                function=SimpleNamespace(name=slot["name"], arguments=slot["arguments"]),
            )
            for _, slot in sorted(self._tc.items())
        ]


class _CallableToolExecutor:  # pyright: ignore[reportUnusedClass] —— 供 runner.py 跨文件 import
    """Default zero-injection executor: call the Python function by name."""

    def __init__(self, fn_map: Dict[str, Callable[..., Any]]):
        self._fn = fn_map

    async def execute(self, call: Any, ctx: Any) -> Any:
        fn = self._fn.get(call.function.name)
        if fn is None:
            return {"error": f"unknown tool: {call.function.name}"}
        raw = getattr(call.function, "arguments", None)
        try:
            args: Any = json.loads(raw) if isinstance(raw, str) else (raw or {})
        except Exception:
            args = {}
        result = fn(**args) if isinstance(args, dict) else fn(args)
        if inspect.isawaitable(result):
            result = await result
        return result


def _normalize_tools(  # pyright: ignore[reportUnusedFunction] —— 供 runner.py 跨文件 import，同文件内确实未调用
    tools: List[Any],
) -> Tuple[List[Dict[str, Any]], Dict[str, Callable[..., Any]]]:
    """Split ``tools`` into (LLM schemas, name→callable map).

    Each item may be a bare callable (schema derived from its signature) or a
    dict: a raw OpenAI tool schema, or ``{"schema": <schema>, "fn": <callable>}``.
    """
    schemas: List[Dict[str, Any]] = []
    fn_map: Dict[str, Callable[..., Any]] = {}
    for t in tools:
        if callable(t):
            name = getattr(t, "__name__", None) or "tool"
            schemas.append(_schema_from_callable(t, name))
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


def _schema_from_callable(fn: Callable[..., Any], name: str) -> Dict[str, Any]:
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


def _tc_to_openai(tc: Any) -> Dict[str, Any]:  # pyright: ignore[reportUnusedFunction] —— 供 runner.py 跨文件 import
    return {
        "id": getattr(tc, "id", None),
        "type": "function",
        "function": {"name": tc.function.name, "arguments": tc.function.arguments},
    }


def _result_to_content(result: Any) -> str:  # pyright: ignore[reportUnusedFunction] —— 供 runner.py 跨文件 import
    if isinstance(result, str):
        return result
    try:
        return json.dumps(result, ensure_ascii=False)
    except Exception:
        return str(result)


async def _cancelled(cancel_check: Optional[Callable[[], Any]]) -> bool:  # pyright: ignore[reportUnusedFunction] —— 未接线的历史遗留 helper，留作对照
    if cancel_check is None:
        return False
    try:
        return bool(await cancel_check())
    except Exception:
        return False
