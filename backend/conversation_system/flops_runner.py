"""FlopsRunner —— Flops 产品对 ``flops_agent.Runner`` 的实现。

**位置刻意在产品侧**：内核里出现产品专用 Runner，就等于产品知识又住回内核了。

现状：生产还没跑这个类
----------------------

生产的 ``chat_stream`` 走的是**旧形态**的内核：``AgentLoop(llm, executor, hooks=…)``
加两个钩子类（``_FlopsAgentHooks`` 1012 行 + ``_FlopsRunHooks`` 355 行）加一个闭包
工厂（``_build_chatv2_driver`` 840 行）。产品逻辑塞在 ``ctx.scratch`` 字典里，钩子按
名字取用。

新形态（``Runtime`` → ``Run`` → ``Runner``）已经建好并测过（runtime e2e 17 个用例、
``docs/sample_product.py`` 可直接运行），但**还没接进生产**。把生产迁过来，就是让
``chat_stream`` 变成白皮书那段伪代码的那一步。

覆写点映射（2026-07-22 逐个核实）
---------------------------------

=========================================  ==========================
现有钩子                                     Runner 覆写点
=========================================  ==========================
before_step                                 ``plan_step``
build_request                               ``build_request``
on_chunk                                    ``on_chunk``
on_stream_end                               ``on_stream_end``
build_assistant_message                     ``build_reply``
prepare_dispatch                            ``prepare_dispatch``
before_tool / after_tool                    同名
after_execute                               ``after_execute``
build_tool_message                          ``build_tool_message``
on_step_end / on_tool_result / on_cancelled 同名
on_turn_end                                 ``should_continue``（语义更宽）
finalize                                    ``finalize``
_block_wait / _stage_* / _tool_calls_to_dict  内部 helper，非覆写点
=========================================  ==========================

**曾经的五个「内核缺口」已全部闭合。** 本文件早先那张表列出 ``before_step`` 一步不调
LLM、``on_stream_end``、``prepare_dispatch``、``after_execute`` 交互、产品自定义帧五处
装不进 ``Runner``；那是写这份骨架时的实情。此后内核补齐了 ``plan_step``（返回
``StepPlan.dispatch(...)`` 即本步不调 LLM）、``prepare_dispatch``、``after_execute``
（返回 ``Interaction``，可 proceed / wait_for / suspend）、``on_stream_end``、以及
``emit(ProductEvent(...))``。留着那张表比没有更糟 —— 它会让下一个人以为内核还缺东西，
从而在产品侧硬凑。

迁移怎么走
----------

主要是**改名 + 把 ``ctx.scratch`` 里的状态挪到 ``self``**：per-run Runner 实例本来就是
为了消灭 scratch 字典而设的（状态住在 ``self`` 上，不必按字符串键存取）。

顺序建议：

1. 本类逐个实现覆写点，先原样委托给 ``_build_chatv2_driver`` 造出的闭包 ——
   行为零变化，可用 golden 逐帧验证；
2. 再把闭包体一条条搬进方法，每搬一条跑一次 golden；
3. 全搬完后删掉两个钩子类与闭包工厂。

**不要跳过第 1 步直接重写。** 那样一旦帧序对不上，无从判断是搬错了哪一条。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from flops_agent import Interaction, Runner, StepPlan
from flops_agent.execution import RunStatus


class _HookContext:
    """给旧钩子看的 ``ctx``。

    钩子只用到四样东西（逐个核实过：``emit`` / ``request_id`` / ``scratch`` / ``step``），
    所以桥接面很小。它们全部转成 Runner 上的对应物 —— 尤其 ``scratch``：per-run Runner
    实例的意义正是让状态住在 ``self`` 上，这里先原样透出，等逻辑搬完就随钩子一起消失。
    """

    __slots__ = ("_runner",)

    def __init__(self, runner: "FlopsRunner"):
        self._runner = runner

    @property
    def scratch(self) -> Dict[str, Any]:
        return self._runner.scratch

    @property
    def step(self) -> int:
        return self._runner.step

    @property
    def request_id(self) -> str:
        return self._runner.request_id

    async def emit(self, event: Any) -> None:
        await self._runner.emit(event)


def _to_step_plan(legacy: Any) -> StepPlan:
    """旧 ``hooks.StepPlan``（proceed / skip_llm / stop）→ 实体 ``StepPlan``。

    两者同名而不同 API，**这正是今天在内核契约里撞到的那次同名覆盖**。转换收在这里
    一处：钩子退役时连同本函数一起删，不会留下两套语义并存的余地。
    """
    action = getattr(getattr(legacy, "action", None), "value", None) or str(
        getattr(legacy, "action", "")
    )
    if "skip" in action:
        return StepPlan.dispatch(list(getattr(legacy, "tool_calls", None) or []))
    if "stop" in action:
        return StepPlan.finish(str(getattr(legacy, "reason", "") or "stop"))
    return StepPlan.call_llm()


class FlopsRunner(Runner):
    """Flops 的一轮对话执行。

    **尚未接入生产** —— 生产 chat_v2 仍走 AgentLoop + 两个钩子类。覆写点按模块文档
    里的映射逐个搬进来，每搬一条跑一次 golden。

    **第一步：原样委托。** 每个覆写点只把调用转给现有钩子对象，行为逐帧不变，
    可以用 golden 验证「换了驱动方式而输出没变」这一件事。之后再把钩子方法体一条条
    搬进这里，每搬一条验一次 —— 跳过这一步直接重写的话，帧序一旦对不上就无从判断
    是搬错了哪条。
    """

    #: 产品把旧钩子对象与 scratch 交给它；两者都会随迁移完成而消失。
    hooks: Any = None

    def __init__(self, *, runtime: Any, session: Any, query: Any, run: Any):
        super().__init__(runtime=runtime, session=session, query=query, run=run)
        self.hooks = getattr(runtime, "product_hooks", None)
        self.scratch: Dict[str, Any] = getattr(runtime, "product_scratch", None) or {}
        self.request_id: str = getattr(runtime, "request_id", "") or ""
        self._ctx = _HookContext(self)

    # ── 委托：每个覆写点一行 ────────────────────────────────────────────────

    async def plan_step(self) -> StepPlan:
        if self.hooks is None:
            return await super().plan_step()
        return _to_step_plan(await self.hooks.before_step(self._ctx))

    async def build_request(self) -> Dict[str, Any]:
        if self.hooks is None:
            return await super().build_request()
        return await self.hooks.build_request(self._ctx)

    async def on_chunk(self, chunk: Any) -> None:
        if self.hooks is not None:
            await self.hooks.on_chunk(chunk, self._ctx)

    async def on_stream_end(self) -> None:
        if self.hooks is not None:
            await self.hooks.on_stream_end(self._ctx)

    async def prepare_dispatch(self, tool_calls: List[Any]) -> Optional[List[Any]]:
        if self.hooks is None:
            return await super().prepare_dispatch(tool_calls)
        return await self.hooks.prepare_dispatch(tool_calls, self._ctx)

    async def before_tool(self, call: Any) -> tuple:
        if self.hooks is None:
            return await super().before_tool(call)
        return await self.hooks.before_tool(call, self._ctx)

    async def build_tool_message(self, call: Any, result: Any) -> Optional[dict]:
        if self.hooks is None:
            return await super().build_tool_message(call, result)
        return await self.hooks.build_tool_message(call, result, self._ctx)

    async def after_execute(self, call: Any, result: Any, index: int) -> Interaction:
        if self.hooks is None:
            return await super().after_execute(call, result, index)
        return await self.hooks.after_execute(call, result, index, self._ctx)

    async def after_tool(self, call: Any, result: Any) -> Any:
        if self.hooks is None:
            return await super().after_tool(call, result)
        return await self.hooks.after_tool(call, result, self._ctx)

    async def on_tool_result(self, call: Any, result: Any, index: int) -> None:
        if self.hooks is not None:
            await self.hooks.on_tool_result(call, result, index, self._ctx)

    async def on_step_end(self) -> None:
        if self.hooks is not None:
            await self.hooks.on_step_end(self._ctx)

    async def on_cancelled(self) -> None:
        if self.hooks is not None:
            await self.hooks.on_cancelled(self._ctx)

    async def finalize(self, status: RunStatus) -> None:
        await super().finalize(status)
        if self.hooks is not None:
            await self.hooks.on_loop_end(self._ctx)


__all__ = ["FlopsRunner"]
