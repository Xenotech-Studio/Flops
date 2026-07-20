"""Unit tests for server.py ``_FlopsAgentHooks`` lifecycle methods.

server.py can't be imported standalone (it reads key files at module load), so
we extract the ``_FlopsAgentHooks`` class *source* and exec it in a controlled
namespace: real kernel types (flops_agent.hooks / events / context), and every
server-helper free name auto-stubbed as a MagicMock.  That exercises the actual
method source without importing the whole product.

Run: ``python3 backend/tests/test_flops_agent_hooks.py`` (or via pytest).
"""
import ast
import asyncio
import builtins
import os
import sys
from unittest.mock import MagicMock

_HERE = os.path.dirname(os.path.abspath(__file__))
_BACKEND = os.path.join(_HERE, "..")
_SERVER = os.path.join(_BACKEND, "..", "server.py")
sys.path.insert(0, _BACKEND)

from flops_agent import events as _ev  # noqa: E402
from flops_agent.context import AgentContext  # noqa: E402
from flops_agent.hooks import (  # noqa: E402
    NoOpHooks, ToolGate, ToolAction, StepPlan, StepAction, TurnDecision, TurnAction,
)


def _load_flops_hooks_class():
    """Extract `_FlopsAgentHooks` from server.py and exec it with stubs."""
    src = open(_SERVER, encoding="utf-8").read()
    tree = ast.parse(src)
    cls = next(n for n in tree.body
               if isinstance(n, ast.ClassDef) and n.name == "_FlopsAgentHooks")
    class_src = ast.get_source_segment(src, cls)

    # names bound inside the class (defs) + kernel/base names we provide for real
    provided = {
        "NoOpHooks": NoOpHooks, "ToolGate": ToolGate, "ToolAction": ToolAction,
        "StepPlan": StepPlan, "StepAction": StepAction,
        "TurnDecision": TurnDecision, "TurnAction": TurnAction,
        "_ev": _ev, "AgentContext": AgentContext,
    }
    ns: dict = dict(provided)
    ns["__name__"] = "flops_hooks_under_test"

    # auto-stub every remaining free global the class references
    class _Load(ast.NodeVisitor):
        def __init__(self): self.names = set()
        def visit_Name(self, n):
            if isinstance(n.ctx, ast.Load):
                self.names.add(n.id)
    lv = _Load(); lv.visit(cls)
    for name in lv.names:
        if name in ns or name in dir(builtins):
            continue
        ns[name] = MagicMock(name=name)

    exec(compile(class_src, "<_FlopsAgentHooks>", "exec"), ns)
    return ns["_FlopsAgentHooks"], ns


_FlopsAgentHooks, _NS = _load_flops_hooks_class()


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _ctx(**scratch):
    c = AgentContext(user_id="u1", conversation_id="c1", request_id="r1",
                     messages=[], llm_messages=[])
    c.scratch.update(scratch)
    return c


# ─────────────────────────────────────────────────────────────────────────────
#  finalize
# ─────────────────────────────────────────────────────────────────────────────

def test_finalize_delegates_to_run_hooks():
    hooks = _FlopsAgentHooks()
    run_hooks = MagicMock()
    conv = {"id": "c1"}
    msgs = [{"role": "user", "content": "hi"}]
    ctx = _ctx(
        run_hooks=run_hooks,
        final_conversation=conv,
        final_messages=msgs,
        bound_agent="agent_x",
        model_for_user="gpt-x",
        chat_run_id="run_9",
    )
    _run(hooks.finalize(ctx, "stop"))

    run_hooks.schedule_memory_steward_post_loop.assert_called_once()
    kw = run_hooks.schedule_memory_steward_post_loop.call_args.kwargs
    assert kw["final_conversation"] is conv
    assert kw["final_messages"] is msgs
    assert kw["bound_agent"] == "agent_x"
    assert kw["model_for_user"] == "gpt-x"
    assert kw["chat_run_id"] == "run_9"
    assert "_extract_text_from_message_content" in kw
    print("test_finalize_delegates_to_run_hooks OK")


def test_finalize_noop_without_run_hooks():
    hooks = _FlopsAgentHooks()
    # missing run_hooks → no crash, nothing scheduled
    _run(hooks.finalize(_ctx(final_conversation={}, final_messages=[]), "stop"))
    # missing final state → no crash
    _run(hooks.finalize(_ctx(run_hooks=MagicMock()), "stop"))
    print("test_finalize_noop_without_run_hooks OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} TESTS PASSED")
