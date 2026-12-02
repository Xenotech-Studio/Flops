"""记忆管家跑在框架循环上 —— 策略留 steward，机械归框架。

steward 原有一个手搓的双层循环（阶段 × 轮次、litellm 调用、nudge、工具分发），
是前框架时代的私有复制品。本模块把机械换成 ``flops_agent.Runner``：

- 步循环 / 工具分发 / 打断检查 = 框架 ``Runner.loop``；
- 阶段推进 = ``plan_step``（进阶段注入 phase user 消息，收阶段补合成 ack）；
- nudge-一次-后停 = ``should_continue``；
- 无工具轮不落 assistant（nudge 语义）= ``build_reply`` 返 None；
- litellm.completion（同步非流式）→ 框架 llm seam：整响应拆成四型 chunk 流，
  调用经 to_thread 下放（proxy env / dashscope cache / 模型 kwargs 全在
  steward 侧闭包里，本模块零策略）。

行为以 tests/steward_golden_harness.py 的冻结基准逐字节对拍。
"""
from __future__ import annotations

from typing_extensions import override
import asyncio
from dataclasses import dataclass
from typing import Any, AsyncIterator, Callable, Dict, List, Optional

from flops_agent import Run, StepPlan, Runner, Runtime, Session
from flops_agent.entities.contracts import (
    FinishStreamChunk,
    StreamChunk,
    TextStreamChunk,
    ToolCallStreamChunk,
)


class CompletionAsKernelLLM:
    """同步整响应 completion → 框架流式 llm seam 适配。

    整响应没有"增量"可言，所以这里把一条 assistant message 摊成框架契约的四型
    ``StreamChunk``：正文一条 ``TextStreamChunk``、每个工具调用一条带全名全参数的
    ``ToolCallStreamChunk``、最后一条 ``FinishStreamChunk``。框架累积器照单收下
    （``ToolCallStarted`` 仍由"name 首次出现"触发，整响应下 name 和 arguments 同帧
    到达是合法形态）。
    """

    def __init__(self, call_fn: Callable[[List[Dict[str, Any]], Any, str, int], Any]):
        self._call_fn = call_fn
        self.last_response: Any = None
        self.no_choices: bool = False

    async def acompletion(self, **request: Any) -> AsyncIterator[StreamChunk]:
        messages: List[Dict[str, Any]] = request.get("messages") or []
        tools = request.get("tools")
        try:
            resp = await asyncio.to_thread(self._call_fn, messages, tools, request["phase"], request["step"])
            return self._response_stream(resp)
        except Exception:
            # Leave the handler before raising so the provider exception is not
            # retained as an implicit context on the framework-visible error.
            pass
        raise RuntimeError("Memory steward model request failed") from None

    def _response_stream(self, resp: Any) -> AsyncIterator[StreamChunk]:
        self.last_response = resp
        choices = getattr(resp, "choices", None)
        self.no_choices = not choices

        async def _gen() -> AsyncIterator[StreamChunk]:
            if not choices:
                return
            m = choices[0].message
            content = getattr(m, "content", None)
            if isinstance(content, str) and content:
                yield TextStreamChunk(content)
            for i, tc in enumerate(getattr(m, "tool_calls", None) or []):
                fn = getattr(tc, "function", None)
                name = getattr(fn, "name", None)
                args = getattr(fn, "arguments", None)
                yield ToolCallStreamChunk(
                    index=i,
                    id=getattr(tc, "id", None),
                    name=name if isinstance(name, str) and name else None,
                    arguments_delta=args if isinstance(args, str) and args else None,
                )
            yield FinishStreamChunk(reason="stop")

        async def safe_stream() -> AsyncIterator[StreamChunk]:
            try:
                async for chunk in _gen():
                    yield chunk
                return
            except Exception:
                pass
            raise RuntimeError("Memory steward model response failed") from None

        return safe_stream()


@dataclass
class StewardPolicy:
    """steward 注入的全部策略面（本模块只认这些回调，零 steward import）。"""

    phases: List[str]
    max_turns: int
    done_name: str
    nudge_text: str
    build_phase_user: Callable[[str], str]     # 进阶段时构建 user 消息（recent 的快照在此刻取）
    tools_for: Callable[[str], Any]
    phase_label: Callable[[str], str]
    synth_ack: Callable[[str], str]
    exec_tool: Callable[[str, Dict[str, Any], str], str]
    parse_args: Callable[[Any], Dict[str, Any]]
    log: Callable[[str], None]
    on_usage: Callable[[Any], None]            # 每次 LLM 响应后（收 last_response）


class StewardRunner(Runner):
    @override
    def __init__(self, *, runtime: Runtime, session: Session, run: Run, policy: StewardPolicy):
        super().__init__(runtime=runtime, session=session, query=None, run=run)
        self.p = policy
        self._phase_i = -1
        self._turns = 0
        self._nudged = False
        self._phase_done = False
        self._advance_pending = True
        self._saw_done_in_batch = False

    # ── 阶段机 ───────────────────────────────────────────────────────────────

    def _phase(self) -> str:
        return self.p.phases[self._phase_i]

    def _advance_phase(self) -> bool:
        p = self.p
        if self._phase_i >= 0:
            if not self._phase_done:
                p.log(f"WARNING phase {self._phase()} ended without memory_steward_done")
            self.session.messages.append(
                {"role": "assistant", "content": p.synth_ack(p.phase_label(self._phase()))}
            )
        self._phase_i += 1
        if self._phase_i >= len(p.phases):
            return False
        self.session.messages.append(
            {"role": "user", "content": p.build_phase_user(self._phase())}
        )
        p.log(f"=== phase {self._phase()} ({p.phase_label(self._phase())})")
        self._turns = 0
        self._nudged = False
        self._phase_done = False
        return True

    # ── 框架覆写点 ───────────────────────────────────────────────────────────

    @override
    async def plan_step(self) -> StepPlan:
        if (
            self._advance_pending
            or self._phase_done
            or self._turns >= self.p.max_turns
        ):
            self._advance_pending = False
            if not self._advance_phase():
                return StepPlan.finish("phases_done")
        self._turns += 1
        self.p.log(f"--- turn {self._turns}/{self.p.max_turns} [{self._phase()}]")
        return StepPlan.call_llm()

    @override
    async def build_request(self) -> Dict[str, Any]:
        return {"messages": self.session.messages, "tools": self.p.tools_for(self._phase()),
                "phase": self._phase(), "step": self._turns}

    @override
    async def on_stream_end(self) -> None:
        llm = self.runtime.llm
        self.p.on_usage(getattr(llm, "last_response", None))
        if getattr(llm, "no_choices", False):
            self.p.log("(no choices in response, stop phase)")
            self._advance_pending = True

    @override
    async def build_reply(self) -> Optional[Dict[str, Any]]:
        if not self.tool_calls:
            return None   # 原实现：无工具调用的轮不落 assistant（nudge 语义）
        from flops_agent.tools import tool_call_to_openai
        return {
            "role": "assistant",
            "content": self.assistant_text or "",
            "tool_calls": [tool_call_to_openai(tc) for tc in self.tool_calls],
        }

    @override
    async def execute_tool(self, call: Any, *, stream_sink: Any = None) -> Any:
        name = getattr(call.function, "name", "") or ""
        args = self.p.parse_args(getattr(call.function, "arguments", None))
        tid = getattr(call, "id", None) or ""
        self.p.log(f"tool_call {name} id={tid}")
        result = self.p.exec_tool(name, args, self._phase())
        self.p.log(f"tool_result {name}")
        if name == self.p.done_name:
            self._saw_done_in_batch = True
        return result

    @override
    async def build_tool_message(self, call: Any, result: Any) -> Optional[Dict[str, Any]]:
        return {
            "role": "tool",
            "tool_call_id": getattr(call, "id", None) or "",
            "content": result,
        }

    @override
    async def on_step_end(self) -> None:
        # 不走基类（无 database / 无订阅者，revision 通知多余）
        if self._saw_done_in_batch:
            self._saw_done_in_batch = False
            self._phase_done = True
            self.p.log("(memory_steward_done, next phase)")

    @override
    async def should_continue(self) -> bool:
        if self.tool_calls or self._advance_pending or self._phase_done:
            return True
        if not self._nudged:
            self._nudged = True
            self.p.log("(no tool_calls — nudge: require memory_steward_done or read/edit)")
            self.session.messages.append({"role": "user", "content": self.p.nudge_text})
            return True
        self.p.log("(no tool_calls after nudge, end phase)")
        self._advance_pending = True
        return True

    @override
    async def finalize(self, status: Any) -> None:
        return None


def run_steward_on_kernel(*, call_llm: Callable[[List[Dict[str, Any]], Any, str, int], Any],
                          msg_list: List[Dict[str, Any]], policy: StewardPolicy) -> None:
    """同步入口（steward 本就跑在 to_thread 工作线程里）：框架 drive 一轮到底。"""
    runtime = Runtime(llm=CompletionAsKernelLLM(call_llm))
    session = Session("memstew", messages=msg_list)
    run = Run("memstew")
    runner = StewardRunner(runtime=runtime, session=session, run=run, policy=policy)
    asyncio.run(runner.drive())


__all__ = ["CompletionAsKernelLLM", "StewardPolicy", "StewardRunner", "run_steward_on_kernel"]
