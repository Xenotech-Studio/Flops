"""Golden-frame regression test for the agent loop's output stream.

The point of this test is the *flip*: when ``generate_response`` is switched
from its inline body to ``AgentLoop.run()`` + ``_FlopsAgentHooks``, the emitted
stream must not change.  We lock the current behavior into golden fixtures and
diff against them.

Two levels, so it's useful both locally and on the server:

* **event level (runs anywhere)** — drive ``AgentLoop.run()`` with a scripted
  fake LLM + fake tools, dump the ``flops_agent.events`` it yields to a stable
  JSON shape, and compare to ``golden/<scenario>.events.json``.  Kernel-only,
  no server import — this is what verifies the loop skeleton + hook wiring.

* **SSE level (runs where server.py imports)** — same run, but each event is
  rendered through ``server.to_sse`` and compared to
  ``golden/<scenario>.sse.txt``.  Auto-skipped when server can't import (the
  local sandbox); on the server / in CI it locks the exact wire bytes.

Regenerate fixtures after an *intended* change:  ``GOLDEN_UPDATE=1 python3
backend/tests/test_golden_frames.py``.  For the flip itself: capture the
fixtures on ``master`` (pre-flip), then run this test on the flip branch — any
diff is a behavior change to explain.
"""
import asyncio
import json
import os
import sys
from dataclasses import asdict, is_dataclass
from types import SimpleNamespace as SN

_HERE = os.path.dirname(os.path.abspath(__file__))
_BACKEND = os.path.join(_HERE, "..")
_GOLDEN = os.path.join(_HERE, "golden")
sys.path.insert(0, _BACKEND)

from flops_agent.loop import AgentLoop  # noqa: E402
from flops_agent import events as _ev  # noqa: E402

_UPDATE = os.getenv("GOLDEN_UPDATE") == "1"


# ── scripted fakes ───────────────────────────────────────────────────────────

def _chunk(**delta):
    return SN(choices=[SN(delta=SN(**delta))])


def _tc(index=0, id=None, name=None, arguments=None):
    return SN(index=index, id=id, function=SN(name=name, arguments=arguments))


class _FakeLLM:
    """Replays a fixed list of chunk-lists, one per step."""

    def __init__(self, scripts):
        self._scripts = scripts
        self._i = 0

    async def acompletion(self, **kw):
        chunks = self._scripts[self._i]
        self._i += 1

        async def _gen():
            for c in chunks:
                yield c
        return _gen()


# ── scenarios: (script per step, tool callables) ─────────────────────────────

def _weather(city):
    return {"city": city, "temp_c": 21}


def _add(a, b):
    return {"sum": int(a) + int(b)}


SCENARIOS = {
    # 1) plain text, no tools
    "plain_text": {
        "scripts": [[_chunk(content="Hello "), _chunk(content="world.")]],
        "tools": [],
    },
    # 2) reasoning then text
    "reasoning_then_text": {
        "scripts": [[
            _chunk(reasoning_content="thinking..."),
            _chunk(content="Answer: 42"),
        ]],
        "tools": [],
    },
    # 3) one tool call, then a text answer
    "single_tool": {
        "scripts": [
            [_chunk(tool_calls=[_tc(0, "c1", "_weather", '{"city":')]),
             _chunk(tool_calls=[_tc(0, None, None, '"Paris"}')])],
            [_chunk(content="It is 21C in Paris.")],
        ],
        "tools": [_weather],
    },
    # 4) two tool calls in one step, then done
    "two_tools_one_step": {
        "scripts": [
            [_chunk(tool_calls=[_tc(0, "c1", "_add", '{"a":1,"b":2}')]),
             _chunk(tool_calls=[_tc(1, "c2", "_weather", '{"city":"NYC"}')])],
            [_chunk(content="done")],
        ],
        "tools": [_add, _weather],
    },
}


# ── event → stable dict (golden shape) ───────────────────────────────────────

def _event_to_dict(e):
    d = {"event": type(e).__name__}
    if is_dataclass(e):
        for k, v in asdict(e).items():
            if k == "exc":  # exception objects aren't stable/serializable
                v = None if v is None else type(v).__name__
            d[k] = v
    return d


async def _collect_events(scenario):
    loop = AgentLoop(
        messages=[{"role": "user", "content": "go"}],
        tools=scenario["tools"],
        llm=_FakeLLM(scenario["scripts"]),
    )
    return [e async for e in loop.run()]


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


# ── golden helpers ───────────────────────────────────────────────────────────

def _golden_path(name, kind):
    return os.path.join(_GOLDEN, f"{name}.{kind}")


def _load_or_update(name, kind, produced: str):
    os.makedirs(_GOLDEN, exist_ok=True)
    path = _golden_path(name, kind)
    if _UPDATE or not os.path.exists(path):
        with open(path, "w", encoding="utf-8") as f:
            f.write(produced)
        return None  # nothing to assert against on (re)generation
    with open(path, encoding="utf-8") as f:
        return f.read()


# ── tests ────────────────────────────────────────────────────────────────────

def test_event_golden():
    """Kernel event stream matches golden for every scenario (runs anywhere)."""
    for name, scenario in SCENARIOS.items():
        events = _run(_collect_events(scenario))
        produced = json.dumps([_event_to_dict(e) for e in events],
                              ensure_ascii=False, indent=2) + "\n"
        golden = _load_or_update(name, "events.json", produced)
        if golden is None:
            print(f"  [event] {name}: golden written")
            continue
        assert produced == golden, (
            f"event stream drift in scenario {name!r}:\n--- produced ---\n{produced}\n"
            f"--- golden ---\n{golden}"
        )
        print(f"  [event] {name}: OK ({len(events)} events)")


def test_sse_golden():
    """SSE wire bytes match golden (only where server.py imports; else skip)."""
    try:
        sys.path.insert(0, os.path.join(_BACKEND, ".."))
        from server import to_sse  # noqa: E402  (heavy; server-only)
    except Exception as e:
        print(f"  [sse] SKIP (server not importable here: {type(e).__name__})")
        return
    for name, scenario in SCENARIOS.items():
        events = _run(_collect_events(scenario))
        produced = "".join(to_sse(e) for e in events)
        golden = _load_or_update(name, "sse.txt", produced)
        if golden is None:
            print(f"  [sse] {name}: golden written")
            continue
        assert produced == golden, f"SSE drift in scenario {name!r}"
        print(f"  [sse] {name}: OK")


# ── streaming tool dispatch + lifecycle-frame seams ──────────────────────────

from flops_agent.hooks import NoOpHooks  # noqa: E402


class _StreamingExecutor:
    """Executor that streams deltas via ctx.stream_sink, then returns a result."""

    def __init__(self, deltas, result):
        self._deltas, self._result = deltas, result

    async def execute(self, call, ctx):
        for d in self._deltas:
            ctx.stream_sink(d)
        return self._result


class _FrameHook(NoOpHooks):
    async def on_tool_executing(self, call, idx, ctx):
        await ctx.emit(_ev.ProductEvent("tool_start", {"index": idx}))

    async def on_tool_result(self, call, result, idx, ctx):
        await ctx.emit(_ev.ProductEvent("tool_call_done", {"index": idx}))


async def _collect(loop):
    return [e async for e in loop.run()]


def test_streaming_dispatch_and_lifecycle_frames():
    loop = AgentLoop(
        messages=[{"role": "user", "content": "go"}],
        tools=[],
        llm=_FakeLLM([[_tc_step("stream_tool")], [_chunk(content="done")]]),
        executor=_StreamingExecutor([{"stdout_append": "a"}, {"stdout_append": "b"}], {"ok": True}),
        hooks=_FrameHook(),
    )
    events = _run(_collect(loop))
    names = [type(e).__name__ for e in events]
    # the dispatch window: ToolExecuting → tool_start → 2 streamed deltas → ToolResult → tool_call_done
    win = names[names.index("ToolExecuting"):names.index("StepCompleted")]
    assert win == ["ToolExecuting", "ProductEvent", "ToolResultDelta", "ToolResultDelta",
                   "ToolResult", "ProductEvent"], win
    tr_deltas = [e for e in events if type(e).__name__ == "ToolResultDelta"]
    assert [e.delta for e in tr_deltas] == [{"stdout_append": "a"}, {"stdout_append": "b"}]
    tr = [e for e in events if type(e).__name__ == "ToolResult"][0]
    assert tr.result == {"ok": True}
    print("test_streaming_dispatch_and_lifecycle_frames OK")


def test_default_executor_emits_no_stream_deltas():
    # callable executor never streams → no ToolResultDelta, no lifecycle frames
    loop = AgentLoop(
        messages=[{"role": "user", "content": "go"}],
        tools=[_weather],
        llm=_FakeLLM([[_tc_step("_weather", '{"city":"X"}')], [_chunk(content="ok")]]),
    )
    events = _run(_collect(loop))
    names = [type(e).__name__ for e in events]
    assert "ToolResultDelta" not in names
    assert "ProductEvent" not in names  # NoOpHooks → no tool_start/done
    print("test_default_executor_emits_no_stream_deltas OK")


def _tc_step(name, args="{}"):
    return _chunk(tool_calls=[_tc(0, "c1", name, args)])


# ── block-wait interaction (after_execute WAIT / SUSPEND) ─────────────────────

import flops_agent.hooks as _hk  # noqa: E402


class _WaitHook(NoOpHooks):
    async def after_execute(self, call, result, idx, ctx):
        await ctx.emit(_ev.ProductEvent("ask_required", {"index": idx}))

        async def _waiter():
            yield ":keepalive\n\n", _hk._UNSET          # one keepalive frame
            yield None, {"status": "answered", "answers": ["a"]}  # resolved result
        return _hk.InteractionPlan.wait(_waiter())


class _SuspendHook(NoOpHooks):
    async def after_execute(self, call, result, idx, ctx):
        return _hk.InteractionPlan.suspend({"kind": "x"})


def test_after_execute_block_wait_polls_then_resolves():
    loop = AgentLoop(
        messages=[{"role": "user", "content": "go"}], tools=[],
        llm=_FakeLLM([[_tc_step("ask_user_question")], [_chunk(content="ok")]]),
        executor=_StreamingExecutor([], {"status": "presented", "questions": [{"q": 1}]}),
        hooks=_WaitHook(),
    )
    events = _run(_collect(loop))
    assert ":keepalive\n\n" in events  # keepalive yielded verbatim during the wait
    tr = [e for e in events if type(e).__name__ == "ToolResult"][0]
    assert tr.result == {"status": "answered", "answers": ["a"]}  # waiter resolved it
    # ordering: ToolExecuting → ask_required → keepalive → ToolResult
    order = [e if isinstance(e, str) else type(e).__name__ for e in events]
    i_exec, i_ka, i_res = (order.index("ToolExecuting"), order.index(":keepalive\n\n"),
                           order.index("ToolResult"))
    assert i_exec < i_ka < i_res
    print("test_after_execute_block_wait_polls_then_resolves OK")


def test_after_execute_suspend_stops_before_result():
    loop = AgentLoop(
        messages=[{"role": "user", "content": "go"}], tools=[],
        llm=_FakeLLM([[_tc_step("t")]]),
        executor=_StreamingExecutor([], {"requires_double_check": True}),
        hooks=_SuspendHook(),
    )
    events = _run(_collect(loop))
    names = [type(e).__name__ for e in events]
    assert names[-1] == "Suspended"
    assert "ToolResult" not in names  # suspend halts before the tool result / writeback
    print("test_after_execute_suspend_stops_before_result OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} GOLDEN TESTS PASSED"
          + ("  (fixtures regenerated)" if _UPDATE else ""))
