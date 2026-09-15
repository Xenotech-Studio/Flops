"""chat_dispatch.execute_tool 必须把框架的派发登记三元组（run_id / tool_call_id / resume_of）
原样带给执行端路由 —— 丢了就等于关掉热重载续派。

背景（2026-09-14 事故）：4d612d22 把 Phase-5.C 的 contextvar 换成 ctx 字段后，
execute_tool 在函数内重建 ToolContext 时漏传这三项 → ``ctx.record_dispatch(task_id=…)``
静默 no-op（登记里永远没有 task_id，日志恒 ``resumed task_ids=0``）、``ctx.resume_of``
恒 None → 每次 uvicorn reload 都把在途的执行端工具**重发一遍 run_tool**（codex 撞
「thread already has an active writer」、claude 同 session 双开、部署跑两份），且 reload
后执行端尚未重连的几秒内还会回「executor offline」，让 agent 误以为派发失败再重派。

Run: ``python3 backend/tests/test_chat_dispatch_dispatch_record_passthrough.py`` (or pytest).
"""
import asyncio
import os
import sys
from types import SimpleNamespace

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from flops_agent import InMemoryRunStore  # noqa: E402
import agent.tools.chat_dispatch as cd  # noqa: E402
from agent.tools.registry import ToolContext  # noqa: E402


class _CapturingRouter:
    """假执行端路由：只记录框架交给它的 ctx，并像 server._execute_via_executor 那样登记 task_id。"""

    def __init__(self) -> None:
        self.seen_ctx = None

    def is_executor_routed(self, function_name: str) -> bool:
        return function_name == "local_exec_command"

    async def dispatch_to_executor(self, tool_call, arguments, ctx):
        self.seen_ctx = ctx
        # 与 server._execute_via_executor 同款：拿到 task_id 后回写派发记录
        ctx.record_dispatch(task_id="task-42", tool_name=ctx.function_name, device_id="dev-a")
        return {"ok": True}


def _call(tcid: str = "call_1"):
    return SimpleNamespace(
        id=tcid,
        function=SimpleNamespace(name="local_exec_command", arguments='{"command": "ls"}'),
    )


def _product_ctx(*, run_id, tcid, resume_of, runtime):
    """FlopsRunner.tool_context 造出来的那种 ctx（带派发登记三元组）。"""
    return ToolContext(
        user_id="u1",
        conversation_id="c1",
        function_name="local_exec_command",
        tool_domains=["/tools"],
        registry=None,
        session=None,
        runtime=runtime,
        run_id=run_id,
        tool_call_id=tcid,
        resume_of=resume_of,
    )


def _with_router(router, coro):
    prev = cd._executor_tool_router
    cd.set_executor_router(router)
    try:
        return asyncio.run(coro)
    finally:
        cd.set_executor_router(prev)


def test_executor_seam_forwards_dispatch_record_triplet():
    """首派：run_id / tool_call_id 到达路由 → record_dispatch 真的落进 RunStore（有 task_id）。"""
    store = InMemoryRunStore()
    runtime = SimpleNamespace(run_store=store)
    router = _CapturingRouter()
    ctx_in = _product_ctx(run_id="run1", tcid="call_1", resume_of=None, runtime=runtime)

    res = _with_router(router, cd._FlopsToolExecutor().execute(_call("call_1"), ctx_in))
    assert res == {"ok": True}
    seen = router.seen_ctx
    assert seen is not None
    assert seen.run_id == "run1"
    assert seen.tool_call_id == "call_1"
    assert seen.resume_of is None
    # 登记必须带 task_id —— 这正是 reload 后续派复用旧 task 的依据
    assert store.pending_dispatches("run1")["call_1"]["task_id"] == "task-42"
    assert store.pending_dispatches("run1")["call_1"]["device_id"] == "dev-a"
    print("test_executor_seam_forwards_dispatch_record_triplet OK")


def test_executor_seam_forwards_resume_of_after_reload():
    """续派：框架从 RunStore 读回的旧登记（含 task_id）经 resume_of 原样到达路由 → 路由据此只等不重发。"""
    store = InMemoryRunStore()
    runtime = SimpleNamespace(run_store=store)
    router = _CapturingRouter()
    old = {"tool_name": "local_exec_command", "task_id": "task-9", "device_id": "dev-a"}
    ctx_in = _product_ctx(run_id="run1", tcid="call_1", resume_of=old, runtime=runtime)

    _with_router(router, cd._FlopsToolExecutor().execute(_call("call_1"), ctx_in))
    seen = router.seen_ctx
    assert seen is not None
    assert seen.resume_of == old, "resume_of 丢失 → reload 后会重发 run_tool（重复执行）"
    assert seen.run_id == "run1" and seen.tool_call_id == "call_1"
    print("test_executor_seam_forwards_resume_of_after_reload OK")


def test_execute_tool_defaults_tool_call_id_from_call():
    """直接调 execute_tool 不显式传 tool_call_id 时，退回 tool_call.id（旧调用点兼容）。"""
    store = InMemoryRunStore()
    runtime = SimpleNamespace(run_store=store)
    router = _CapturingRouter()

    async def _go():
        return await cd.execute_tool(
            _call("call_7"),
            tool_domains=["/tools"], user_id="u1", conversation_id="c1",
            runtime=runtime, run_id="runX",
        )

    _with_router(router, _go())
    seen = router.seen_ctx
    assert seen is not None
    assert seen.tool_call_id == "call_7"
    assert store.pending_dispatches("runX")["call_7"]["task_id"] == "task-42"
    print("test_execute_tool_defaults_tool_call_id_from_call OK")


if __name__ == "__main__":
    test_executor_seam_forwards_dispatch_record_triplet()
    test_executor_seam_forwards_resume_of_after_reload()
    test_execute_tool_defaults_tool_call_id_from_call()
    print("\nALL 3 TESTS PASSED")
