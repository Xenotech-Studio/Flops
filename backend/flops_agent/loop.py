"""Kernel agent loop.

Two entry points, one class:

* ``steps()`` — the thin step-iteration scaffold (step counting + max_steps
  guard + cancel pipe).  The Flops product drives this and keeps its own
  ~3000-line step body inline in ``server.py`` generate_response.  Unchanged.

* ``run()`` — a complete, zero-injection agent loop.  A third-party developer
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

import asyncio
import inspect
import itertools
import json
import logging
from types import SimpleNamespace
from typing import Any, AsyncIterator, Callable, Dict, List, Optional, Tuple

from . import events as _ev
from .context import AgentContext
from .hooks import (
    AgentHooks, NoOpHooks, StepAction, ToolAction, InteractionAction, _UNSET as _INTERACT_UNSET,
)
from .executor import ToolExecutor, ToolContext

logger = logging.getLogger(__name__)

# Sentinel closing a tool's streaming queue (executor finished / errored).
_STREAM_END = object()

# Shared fallback so hooks that implement only part of the surface (e.g. just
# before_tool / after_tool) still drive the loop — missing lifecycle methods
# resolve to NoOp defaults.
_NOOP_HOOKS = NoOpHooks()


def _hook(hooks: Any, name: str):
    """Resolve a lifecycle hook method, falling back to the NoOp default."""
    return getattr(hooks, name, None) or getattr(_NOOP_HOOKS, name)


class AgentLoop:
    """Kernel agent-loop orchestrator.

    ``run()`` needs ``messages`` + ``llm`` (and ``tools`` for anything useful);
    ``steps()`` needs only ``max_steps``.  Everything else is optional with a
    working default, so a third party injects nothing.

    Args:
        messages: conversation list, mutated in place (assistant + tool turns
            are appended as the loop runs).
        tools: list of plain callables (schema derived from the signature) or
            OpenAI tool-schema dicts (optionally ``{"schema": ..., "fn": ...}``).
        llm: an ``LLMStreamClient`` (``acompletion(**kwargs) -> async-iterable``).
        conversation_store: legacy ``steps()`` dependency (unused by ``run()``).
        executor: a ``ToolExecutor``; default runs the callables in ``tools``.
        hooks: an ``AgentHooks``; default ``NoOpHooks`` (no product behavior).
        model: model id merged into each completion request (if the client
            doesn't pin its own).
        max_steps: step bound (-1 = unbounded).
        **completion_kwargs: extra kwargs merged into every ``acompletion`` call.
    """

    def __init__(
        self,
        messages: Optional[List[dict]] = None,
        tools: Optional[list] = None,
        llm: Any = None,
        *,
        conversation_store: Any = None,
        executor: Optional[ToolExecutor] = None,
        hooks: Optional[AgentHooks] = None,
        model: Optional[str] = None,
        max_steps: int = -1,
        context: Optional[AgentContext] = None,
        raise_llm_errors: bool = False,
        **completion_kwargs: Any,
    ):
        self._messages = messages
        self._tools = tools
        self._llm = llm
        self._store = conversation_store
        self._executor = executor
        self._hooks = hooks
        self._model = model
        self._max_steps = max_steps
        self._context = context
        self._raise_llm_errors = raise_llm_errors
        self._completion_kwargs = completion_kwargs

    @property
    def max_steps(self) -> int:
        return self._max_steps

    # ── product-driven scaffold (unchanged) ──────────────────────────────────

    async def steps(
        self,
        *,
        user_id: str = "",
        conversation_id: str = "",
        cancel_check=None,  # async callable → bool
    ) -> AsyncIterator[int]:
        """Async-generator that yields step numbers.

        Terminates silently when max_steps is reached or cancellation is
        detected.  The product wraps this with its own transport-level
        cancel-handling (SSE cancelled frame, etc.).
        """
        for step in itertools.count():
            if self._max_steps >= 0 and step >= self._max_steps:
                logger.info(
                    "agent loop: max_steps=%d reached user=%s conv=%s",
                    self._max_steps, user_id, conversation_id,
                )
                return

            if cancel_check is not None:
                try:
                    if await cancel_check():
                        logger.info(
                            "agent loop: cancelled user=%s conv=%s at step=%d",
                            user_id, conversation_id, step,
                        )
                        return
                except Exception:
                    pass

            yield step

    # ── zero-injection loop ──────────────────────────────────────────────────

    async def run(self, *, cancel_check=None) -> AsyncIterator[Any]:
        """Run the agent to completion, yielding ``flops_agent.events``.

        ``cancel_check`` is an optional ``async () -> bool`` probed before each
        step and each tool dispatch; a truthy result yields ``Cancelled`` and
        stops.
        """
        if self._llm is None:
            raise ValueError("AgentLoop.run() requires an `llm` (LLMStreamClient)")

        hooks: AgentHooks = self._hooks or NoOpHooks()
        schemas, fn_map = _normalize_tools(self._tools or [])
        executor: ToolExecutor = self._executor or _CallableToolExecutor(fn_map)
        if self._context is not None:
            # Product-injected context: pre-seeded ids + scratch, and possibly a
            # separate llm_messages projection list (mirrored below on append).
            ctx = self._context
            messages = ctx.messages if self._messages is None else self._messages
        else:
            messages = self._messages if self._messages is not None else []
            ctx = AgentContext(messages=messages, llm_messages=messages)
        # Dual-list support: when the product maintains a distinct LLM projection
        # list, mirror every turn the loop appends into it as well.
        llm_messages = ctx.llm_messages if ctx.llm_messages is not None else messages

        def _append_turn(msg: dict) -> None:
            messages.append(msg)
            if llm_messages is not messages:
                llm_messages.append(msg)

        # loop-start seam (product: context_projection_l1 / title entry frames)
        await _hook(hooks, "on_loop_start")(ctx)
        for event in ctx.drain_events():
            yield event

        step = 0
        while True:
            if self._max_steps >= 0 and step >= self._max_steps:
                yield _ev.LoopFinished(reason="max_steps")
                await _hook(hooks, "finalize")(ctx, "max_steps")
                return
            if await _cancelled(cancel_check):
                await _hook(hooks, "on_cancelled")(ctx)
                yield _ev.Cancelled()
                return
            ctx.step = step

            # 0) step plan: normal / skip-LLM (resume + bridges) / stop
            plan = await _hook(hooks, "before_step")(ctx)
            for event in ctx.drain_events():
                yield event
            if plan.action is StepAction.STOP:
                yield _ev.LoopFinished(reason=plan.reason or "stop")
                await _hook(hooks, "finalize")(ctx, plan.reason or "stop")
                return

            if plan.action is StepAction.SKIP_LLM:
                # Product already appended the assistant.tool_calls turn; just dispatch.
                tool_calls = list(plan.tool_calls)
            else:
                # 1) build the completion request (product-owned or kernel default)
                req = await _hook(hooks, "build_request")(ctx)
                for event in ctx.drain_events():  # e.g. step_timings
                    yield event
                if req is None:
                    req = {"messages": messages, "stream": True}
                    if schemas:
                        req["tools"] = schemas
                    if self._model:
                        req["model"] = self._model
                    req.update(self._completion_kwargs)
                try:
                    stream = await self._llm.acompletion(**req)
                except Exception as e:  # provider/setup error → terminal
                    if self._raise_llm_errors:
                        # product mode: let the host's own error handler classify,
                        # persist and emit its error frame
                        raise
                    logger.exception("agent loop: acompletion failed")
                    yield _ev.Error(str(e), e)
                    await _hook(hooks, "finalize")(ctx, "error")
                    return

                # 2) parse the stream into structured events (product may transform)
                acc = _StreamAccumulator()
                on_event = _hook(hooks, "on_event")
                async for chunk in stream:
                    # per-chunk cancel probe (mirrors the wired product loop): a
                    # cancel mark set mid-stream stops the run without draining
                    # the remaining upstream tokens
                    if await _cancelled(cancel_check):
                        await _hook(hooks, "on_cancelled")(ctx)
                        yield _ev.Cancelled()
                        return
                    for event in acc.feed(chunk):
                        event = await on_event(event, ctx)
                        # drain BEFORE the stream event: frames a hook stages upon
                        # seeing a delta (e.g. first-token timings) logically precede it
                        for e in ctx.drain_events():
                            yield e
                        if event is not None:
                            yield event

                # 3) commit the assistant turn (product may reshape it)
                tool_calls = acc.tool_calls()
                assistant_msg = await _hook(hooks, "build_assistant_message")(
                    acc.text, acc.reasoning, tool_calls, ctx
                )
                if assistant_msg is None:
                    assistant_msg = {"role": "assistant", "content": acc.text or ""}
                    if acc.reasoning:
                        assistant_msg["reasoning_content"] = acc.reasoning
                    if tool_calls:
                        assistant_msg["tool_calls"] = [_tc_to_openai(tc) for tc in tool_calls]
                _append_turn(assistant_msg)

            # 3.5) dispatch prep: the product may rewrite the dispatch list (e.g.
            # auto-inject open_tool_packages ahead of a closed-package tool) and
            # run pre-dispatch persistence.  The assistant turn above was already
            # shaped by build_assistant_message (which sees the same rewrite).
            prepared = await _hook(hooks, "prepare_dispatch")(tool_calls, ctx)
            for event in ctx.drain_events():
                yield event
            if prepared is not None:
                tool_calls = list(prepared)

            # announce every call up-front (params complete → waiting state),
            # matching the product contract: all ready frames precede execution
            for idx, call in enumerate(tool_calls):
                yield _ev.ToolCallReady(idx, call.function.name, call.function.arguments)

            # 4) dispatch each tool call through the hooks + executor
            for idx, call in enumerate(tool_calls):
                if await _cancelled(cancel_check):
                    await _hook(hooks, "on_cancelled")(ctx)
                    yield _ev.Cancelled()
                    return

                gate = await hooks.before_tool(call, ctx)
                for event in ctx.drain_events():
                    yield event

                if gate.action is ToolAction.SUSPEND:
                    yield _ev.Suspended(gate.marker)
                    return

                if gate.action is ToolAction.DENY:
                    result = gate.result
                else:
                    run_call = gate.effective_call or call
                    yield _ev.ToolExecuting(idx)
                    # dispatch-start frames (product tool_start / stream-open marker)
                    await _hook(hooks, "on_tool_executing")(run_call, idx, ctx)
                    for event in ctx.drain_events():
                        yield event
                    # streaming dispatch: the executor may call ctx.stream_sink(delta)
                    # to stream incremental output; each delta becomes a ToolResultDelta.
                    # A non-streaming executor (the callable default) never calls it, so
                    # no ToolResultDelta is emitted and the frame stream is unchanged.
                    async for event, result in self._dispatch(executor, run_call, ctx, idx):
                        if event is not None:
                            yield event

                    # post-execute interaction: the tool may need a user decision
                    # (ask_user_question presented / sensitive requires_double_check).
                    # Product either suspends the run or block-waits in-line (poll +
                    # keepalive frames) and resolves the result (re-exec / answer).
                    plan = await _hook(hooks, "after_execute")(run_call, result, idx, ctx)
                    for event in ctx.drain_events():
                        yield event
                    if plan.action is InteractionAction.SUSPEND:
                        yield _ev.Suspended(plan.marker)
                        return
                    if plan.action is InteractionAction.WAIT:
                        async for wevent, wresult in plan.waiter:
                            if wevent is not None:
                                yield wevent
                            if wresult is not _INTERACT_UNSET:
                                result = wresult
                    elif plan.result is not _INTERACT_UNSET:
                        result = plan.result

                result = await hooks.after_tool(call, result, ctx)
                for event in ctx.drain_events():
                    yield event

                tool_msg = await _hook(hooks, "build_tool_message")(call, result, ctx)
                if tool_msg is None:
                    tool_msg = {
                        "role": "tool",
                        "tool_call_id": getattr(call, "id", None),
                        "content": _result_to_content(result),
                    }
                _append_turn(tool_msg)
                ok = not (isinstance(result, dict) and result.get("error"))
                yield _ev.ToolResult(idx, call.function.name, result, ok=ok)
                # dispatch-done frames (product tool_call_done)
                await _hook(hooks, "on_tool_result")(call, result, idx, ctx)
                for event in ctx.drain_events():
                    yield event

            # 5) step end (product: history_revision, vision-inject, step frames)
            had_tools = bool(tool_calls)
            ctx.scratch["had_tools"] = had_tools
            await _hook(hooks, "on_step_end")(ctx)
            for event in ctx.drain_events():
                yield event
            if had_tools:
                yield _ev.StepCompleted(step)

            # 6) turn end: continue the same run (drained events) or stop
            decision = await _hook(hooks, "on_turn_end")(ctx)
            for event in ctx.drain_events():
                yield event
            if decision.should_continue(had_tools):
                step += 1
                continue
            # loop-end seam before the terminal frame (product: usage)
            await _hook(hooks, "on_loop_end")(ctx)
            for event in ctx.drain_events():
                yield event
            yield _ev.LoopFinished(reason=decision.reason or "stop")
            await _hook(hooks, "finalize")(ctx, decision.reason or "stop")
            return

    async def _dispatch(self, executor, call, ctx, idx):
        """Run one tool with streaming support.

        Yields ``(ToolResultDelta, None)`` for each delta the executor streams
        via ``ctx.stream_sink``, then a final ``(None, result)`` carrying the
        return value.  A non-streaming executor never calls the sink, so the
        only tuple is the final ``(None, result)`` — no ToolResultDelta.
        """
        q: asyncio.Queue = asyncio.Queue()
        tctx = ToolContext(
            user_id=ctx.user_id,
            conversation_id=ctx.conversation_id,
            function_name=call.function.name,
            tool_domains=[],
            stream_sink=q.put_nowait,
        )

        async def _runner():
            try:
                return await executor.execute(call, tctx)
            finally:
                q.put_nowait(_STREAM_END)

        task = asyncio.create_task(_runner())
        while True:
            delta = await q.get()
            if delta is _STREAM_END:
                break
            yield _ev.ToolResultDelta(idx, delta), None
        try:
            result = await task
        except Exception as e:
            logger.exception("agent loop: tool %s failed", call.function.name)
            result = {"error": str(e)}
        yield None, result


# ──────────────────────────────────────────────────────────────────────────────
#  Internals: stream parsing, tool normalization, the default callable executor
# ──────────────────────────────────────────────────────────────────────────────


class _StreamAccumulator:
    """Turns an OpenAI/LiteLLM chunk stream into events + assembled state.

    ``feed(chunk)`` yields ``TextDelta`` / ``ReasoningDelta`` / ``ToolCallStarted``
    / ``ToolCallArgsDelta`` as fragments arrive, accumulating full text,
    reasoning, and per-index tool calls.
    """

    def __init__(self) -> None:
        self.text = ""
        self.reasoning = ""
        self._tc: Dict[int, Dict[str, Any]] = {}
        self._named: set = set()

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


class _CallableToolExecutor:
    """Default zero-injection executor: call the Python function by name."""

    def __init__(self, fn_map: Dict[str, Callable[..., Any]]):
        self._fn = fn_map

    async def execute(self, call: Any, ctx: Any) -> Any:
        fn = self._fn.get(call.function.name)
        if fn is None:
            return {"error": f"unknown tool: {call.function.name}"}
        raw = getattr(call.function, "arguments", None)
        try:
            args = json.loads(raw) if isinstance(raw, str) else (raw or {})
        except Exception:
            args = {}
        result = fn(**args) if isinstance(args, dict) else fn(args)
        if inspect.isawaitable(result):
            result = await result
        return result


def _normalize_tools(tools: list) -> Tuple[List[dict], Dict[str, Callable[..., Any]]]:
    """Split ``tools`` into (LLM schemas, name→callable map).

    Each item may be a bare callable (schema derived from its signature) or a
    dict: a raw OpenAI tool schema, or ``{"schema": <schema>, "fn": <callable>}``.
    """
    schemas: List[dict] = []
    fn_map: Dict[str, Callable[..., Any]] = {}
    for t in tools:
        if callable(t):
            name = getattr(t, "__name__", None) or "tool"
            schemas.append(_schema_from_callable(t, name))
            fn_map[name] = t
        elif isinstance(t, dict):
            schema = t.get("schema", t)
            schemas.append(schema)
            fn = t.get("fn")
            name = ((schema.get("function") or {}).get("name")
                    if isinstance(schema, dict) else None) or getattr(fn, "__name__", None)
            if fn is not None and name:
                fn_map[name] = fn
    return schemas, fn_map


def _schema_from_callable(fn: Callable[..., Any], name: str) -> dict:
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


def _tc_to_openai(tc: Any) -> dict:
    return {
        "id": getattr(tc, "id", None),
        "type": "function",
        "function": {"name": tc.function.name, "arguments": tc.function.arguments},
    }


def _result_to_content(result: Any) -> str:
    if isinstance(result, str):
        return result
    try:
        return json.dumps(result, ensure_ascii=False)
    except Exception:
        return str(result)


async def _cancelled(cancel_check) -> bool:
    if cancel_check is None:
        return False
    try:
        return bool(await cancel_check())
    except Exception:
        return False
