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


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} GOLDEN TESTS PASSED"
          + ("  (fixtures regenerated)" if _UPDATE else ""))
