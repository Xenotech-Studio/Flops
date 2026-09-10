"""Runner —— 驱动一轮执行的机器。

**每轮实例化一个**，产品继承它覆写步骤：

    class MyRunner(Runner):
        async def build_request(self):
            req = await super().build_request()
            req["messages"] = [self.system_message()] + req["messages"]
            return req

    runtime.runner = MyRunner        # 赋「类」，不是实例

为什么是「每轮一个实例」而不是「进程级单例 + 一堆钩子」：一轮执行有大量中间状态
（累积的正文、思考时段、本步工具调用、计时打点）。单例装不下它们，就只能找个共享
字典传来传去 —— 那正是要摆脱的东西。
每轮一个实例后，``self`` 天然就是状态容器，中间状态变成有类型的实例属性。

覆写点按一轮执行的自然顺序排列，每个都有能跑通的默认实现：

======================  ==========================================================
步骤                     职责
======================  ==========================================================
``accept_query()``       把这次的贡献落进历史（无贡献则跳过）
``build_request()``      历史 + 工具 → LLM 请求参数
``on_chunk()``           原始 chunk 到达（usage / finish_reason 等只在这里可见）
``on_event()``           解析出的事件即将投递（可改写或吞掉）
``consume_stream()``     一次尝试的整条流消费（重试编排仍归 stream_llm）
``build_reply()``        流结束 → 组装 assistant 消息
``before_tool()``        工具执行前的裁决（放行 / 改写 / 拒绝 / 挂起）
``execute_tool()``       实际执行
``after_tool()``         结果整形
``should_continue()``    还要再来一步吗
``finalize()``           收尾（落库等）
``on_llm_stream_retry()`` 流中途失败即将整步重发（复位半截下游状态）
======================  ==========================================================
"""
from __future__ import annotations

from typing_extensions import override
import asyncio
import json
import logging
import time
from datetime import datetime
import uuid
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, Optional, cast, Set

from flops_agent.entities import events as _ev
from flops_agent.seams.database import sync_session
from .execution import Run, RunStatus
from .interaction import UNSET, Interaction, InteractionKind, InteractionRequest, StepPlan, ToolAction, ToolGate
from .stream import StreamAccumulator
from flops_agent.tools.schema import result_to_content, tool_call_from_dict, tool_call_to_openai
from flops_agent.entities.query import Contributor, Query
from flops_agent.entities.session import Session

if TYPE_CHECKING:  # 只给静态分析看：runtime.py 反向 import 本模块，运行期不能真 import
    from flops_agent.entities.agent import Agent
    from .runtime import Runtime

logger = logging.getLogger(__name__)


#: 静默救回：system 兜底通道的尾部提示模板（``{reasoning}`` 处代入被救回的思考）。
SILENT_REPLY_NUDGE_TEMPLATE = (
    "你上一步只输出了内部思考、没有输出正文 —— 用户看不到思考，表现为你毫无回应。"
    "你当时的思考是：\n\n{reasoning}\n\n"
    "现在请把最终回复直接写在正文里发给用户；不要提及这次提醒，也不要再只输出思考。"
)

#: 静默救回：``reasoning_prefill`` 通道在原思考末尾追加的引导句。
SILENT_REPLY_REASONING_CUE = "Ok, now let me write the actual reply to the user."

#: 静默救回：``content_prefill`` 通道预填的正文开头。
SILENT_REPLY_CONTENT_PREFIX = "好的，"


def _with_system(messages: List[Dict[str, Any]], text: str) -> List[Dict[str, Any]]:
    """返回带 system 的**新列表**，不改原历史 —— 身份是 wire 层的事，不该写进落库的历史。

    已有 system 时合并到它前面而不是再插一条：多条 system 消息在各家 provider 上
    处理不一致（有的合并、有的只认第一条、有的报错），不该让人设是否生效取决于
    换了哪个模型。
    """
    if messages and messages[0].get("role") == "system":
        existing = str(messages[0].get("content") or "")
        merged = f"{text}\n\n{existing}" if existing else text
        return [{**messages[0], "content": merged}] + list(messages[1:])
    return [{"role": "system", "content": text}] + list(messages)


class Runner:
    """一轮执行。默认实现就是一个能跑的朴素 agent 循环。"""

    def __init__(
        self,
        *,
        runtime: "Runtime",
        session: Session,
        query: Optional[Query],
        run: Run,
    ):
        self.runtime = runtime
        self.session = session
        self.query = query
        self.run = run

        # ── 本轮状态（原先散在 scratch 里的那些）──────────────────────────
        self.step = 0
        self.assistant_text = ""
        self.reasoning_text = ""
        self.finish_reason: Optional[str] = None
        self.usage: Any = None
        self.tool_calls: List[Any] = []
        self.stream_acc: Optional[StreamAccumulator] = None
        """本步流式尝试的活体累积器（:meth:`stream_llm` 置入，逐 chunk 现改）。

        ``self.assistant_text`` / ``reasoning_text`` / ``tool_calls`` 只在流**正常走完**后
        才从它提交（见 :meth:`stream_llm` 末尾）——``consume_stream`` 返回 ``False``（打断）
        或抛 ``CancelledError`` 时都不会走到那一步，三个字段仍停在本步顶的重置值。取消 /
        中途打断的收尾如果需要"目前已经攒出了多少"，读这个字段（``.text`` / ``.reasoning`` /
        ``.tool_calls()``），不要在 ``on_chunk`` 里另起一份平行累积——那是两处各自维护、
        迟早漂移的重复劳动，真实事故：产品层一度专门为打断快照场景手搓了一套。"""
        #: 续派：本步派发的是上一进程已经派出去过的调用；``{tool_call_id: 派发记录}``。
        #: 空 = 正常派发。见 :meth:`resume_dispatch_plan`。
        self.resuming: Dict[str, Dict[str, Any]] = {}
        self.suspend_marker: Optional[Dict[str, Any]] = None
        """非空表示这一轮停在了「等用户拍板」处，终态为 ``SUSPENDED``。"""
        self.stopped_reason = ""
        """``plan_step`` 决定就此结束时的原因。"""
        self.reply_rescue: Optional[Dict[str, Any]] = None
        """静默救回（只思考不说话）的在途状态；见 :meth:`arm_reply_rescue`。"""
        self.reply_rescue_attempts = 0
        """本轮已武装过几次静默救回（上限 ``runtime.silent_reply_max_rescues``）。"""
        self.revision = 0
        """历史修订号，每次落库自增（随 HistoryChanged 发给客户端）。"""
        self.keys: Optional[Mapping[str, Any]] = None
        """本轮的解密密钥（零知识加密下由请求带入，框架只透传）。"""
        self.context: Any = None
        """产品层的本轮上下文（``Runtime.start(context=…)`` 透传，框架不解释）。"""

    # ── 便捷访问 ─────────────────────────────────────────────────────────────

    @property
    def messages(self) -> List[Dict[str, Any]]:
        """会话历史。就地追加 —— assistant / tool 轮直接进 session。"""
        return self.session.messages

    async def emit(self, event: Any) -> None:
        """产出一个事件（进 log + 发给在线订阅者）。"""
        await self.run.emit(event)

    # ── 主循环：通常不覆写 ───────────────────────────────────────────────────

    async def drive(self) -> RunStatus:
        """跑完这一轮。由 ``Runtime`` 在后台任务里调用，异常不外泄。

        任务被**取消**（产品层 ``run.task.cancel()`` / 关停）时不吞：收尾后原样上抛，否则
        关停会挂住。但终态与订阅者唤醒不能因此丢掉 —— 不 ``finish`` 的话订阅者永远等不到
        哨兵。会话标记（活跃 / 挂起）在取消路径**不清**：关停中断的 run 由 recovery 续跑，
        重载窗口内标记必须还在；用户主动停止走的是 ``stop_requested``（loop 内），照常清。
        """
        status = RunStatus.DONE
        error: Optional[BaseException] = None
        error_message: Optional[str] = None
        cancelled = False
        try:
            await self.accept_query()
            await self.on_loop_start()
            status = await self.loop()
        except asyncio.CancelledError:
            cancelled = True
            status = RunStatus.STOPPED
            if self.run.stop_requested:
                # 显式停止 + 硬取消（产品层 stop() 后 task.cancel()，不等这一步跑完）：
                # 与 loop 内的 stop_requested 路径同样收尾 —— 打断快照 + Cancelled 事件。
                # 关停引起的取消（未 stop_requested）不发：那不是"用户停了"，是"进程要走了"。
                try:
                    await self.on_cancelled()
                    await self.emit(_ev.Cancelled())
                except Exception:
                    logger.exception("on_cancelled failed run=%s", self.run.id)
        except Exception as e:                      # noqa: BLE001 —— 终态要落到 Run 上
            logger.exception("runner failed run=%s", self.run.id)
            status, error = RunStatus.FAILED, e
            try:
                error_message = self.describe_error(e)
            except Exception:
                logger.exception("describe_error failed run=%s", self.run.id)
                error_message = str(e) or type(e).__name__
            # Error 事件经 Runner.emit 发（产品层的序列化边界在那里），finish 不再重复发。
            # 顺序与"发帧 → finalize → finish"的历史一致：finalize 里收尾时错误已告知订阅者。
            try:
                await self.emit(_ev.Error(message=error_message, exc=e))
            except Exception:
                logger.exception("emit Error failed run=%s", self.run.id)
        try:
            await self.finalize(status)
        except Exception:
            logger.exception("runner finalize failed run=%s", self.run.id)
        await self.run.finish(status, error=error, error_message=error_message, emit_error=False)
        if cancelled:
            await self._safe_on_run_end(status)
            raise asyncio.CancelledError()
        # 会话上的活跃 / 挂起标记随本轮收束结算（放在 finish 之后：RunStore 已落终态，
        # 守卫的判活口径才是准的）。判据用 suspend_marker 而非 status —— 它是挂起与否的直接信号。
        self.runtime.settle_session_markers(self.session, self.run.id, self.suspend_marker)
        await self._safe_on_run_end(status)
        return status

    async def _safe_on_run_end(self, status: RunStatus) -> None:
        try:
            await self.on_run_end(status)
        except Exception:
            logger.exception("on_run_end failed run=%s", self.run.id)

    async def loop(self) -> RunStatus:
        """步循环：每一圈 = 步前守卫 → 跑一步（:meth:`run_step`）→ 问这轮到头了没（:meth:`ending_after_step`）。
        返回这一轮的终态：DONE（收束）、STOPPED（被停止）、SUSPENDED（等用户拍板）。"""
        while True:
            if self.run.stop_requested:            # 步前：已被要求停，不再起新的一步
                return await self._end_stopped()
            step_completed = await self.run_step()
            ending = await self.ending_after_step(step_completed)
            if ending is not None:
                return ending
            self.step += 1

    async def ending_after_step(self, step_completed: bool) -> Optional[RunStatus]:
        """一步跑完后判定这一轮是否到头。返回终态即结束，``None`` = 再来一步。
        按优先级：中途被打断 → 挂起等用户 → 步体显式收束 → 静默救回加步 → ``should_continue``。通常不覆写。"""
        if not step_completed:
            # 流式或工具分发途中被打断 —— 不等这一步跑完
            return await self._end_stopped()
        if self.suspend_marker is not None:
            return RunStatus.SUSPENDED             # 停在等用户拍板处，等另一次请求续起
        if self.stopped_reason:
            await self.emit(_ev.LoopFinished(reason=self.stopped_reason))
            return RunStatus.DONE
        if self.reply_rescue is not None and not self.reply_rescue.get("applied"):
            # 静默救回已武装：不进收束判定，直接追加一步 ——
            # ``apply_reply_rescue`` 会在下一步的请求上注入引导。
            # 次数上限在 arm 处把守，这里不会循环。
            return None
        if not await self.should_continue():
            await self.on_loop_end()
            await self.emit(_ev.LoopFinished(reason="stop"))
            return RunStatus.DONE
        return None

    async def _end_stopped(self) -> RunStatus:
        """被停止的统一收尾：打断收尾钩子 + Cancelled 事件 → STOPPED。"""
        await self.on_cancelled()
        await self.emit(_ev.Cancelled())
        return RunStatus.STOPPED

    async def run_step(self) -> bool:
        """一步：请求 LLM、消费流、落 assistant 轮、分发工具。

        返回 ``False`` 表示中途被打断 —— **打断要逐 chunk 检查**，而不是等到步边界：
        用户按下停止后还硬把这一步跑完（可能几十秒的工具调用），体感上就是没反应。
        """
        self.assistant_text = ""
        self.reasoning_text = ""
        self.tool_calls = []
        self.finish_reason = None
        self.stream_acc = None

        # 本步计划：常态调 LLM；恢复 / 桥接时直接派发已有调用；也可就此结束
        plan = await self.plan_step()
        if plan.stop:
            self.stopped_reason = plan.reason
            return True
        if plan.skip_llm:
            self.tool_calls = list(plan.tool_calls)
        else:
            if not await self.stream_llm():
                return False
            if self.arm_reply_rescue():
                return True    # 静默步不落空 assistant 轮，下一步带引导重发
            self.absorb_reply_rescue()
            reply = await self.build_reply()
            if reply is not None:
                self.session.append(reply)

        # 派发前可改写整个列表（增删换序），粒度是列表而非单个调用。
        # 无调用时不进这里：「凭空注入」属于 plan_step 的职责（本步直接派发这些），
        # 而本方法的语义是「调整模型要求的那批」。分清二者也避免了一个死循环陷阱 ——
        # 每步都无条件注入会让 should_continue 永远为真。
        if self.tool_calls:
            prepared = await self.prepare_dispatch(self.tool_calls)
            if prepared is not None:
                self.tool_calls = list(prepared)
            # 派发前先落库、再登记：进程若死在工具执行期间，重启后续起靠的就是
            # 「尾条 assistant.tool_calls 已在历史里 + store 里有这批登记」两件事。
            await self.before_dispatch()
            self.record_dispatches()

        # 先把这批调用全部通告（参数已齐），再逐个执行：客户端一次拿到整批「待执行」，
        # 而不是执行到第 N 个才知道有第 N 个。
        for index, call in enumerate(self.tool_calls):
            await self.emit(_ev.ToolCallReady(index, call.function.name, call.function.arguments))
        for index, call in enumerate(self.tool_calls):
            if self.run.stop_requested:
                return False
            if not await self.handle_tool_call(index, call):
                return True                # 挂起：本轮到此为止，等续起
        # 循环间隔点：本步工具跑完、下次调模型之前 —— deliver="step" 的插话在此投递。
        # 只在工具步做：纯文本步已是收束点，交给 should_continue 的 pending_input
        # （在那里投递才会续跑；在这里投递会落进历史却没有下一步去回应它）。
        if self.tool_calls:
            self.append_arrivals(await self.pending_step_input())
        # on_step_end 每步都调（纯文本步同样「结束了」，同样要落库与通知）；
        # StepCompleted 这个**事件**才与工具绑定 —— 它的语义是「一批工具跑完了」。
        await self.on_step_end()
        if self.tool_calls:
            await self.emit(_ev.StepCompleted(self.step))
        return True

    async def stream_llm(self) -> bool:
        """调 LLM 并消费流。返回 ``False`` 表示中途被打断。

        流已开始产出之后的失败（如 litellm ``MidStreamFallbackError``）：按
        ``runtime.llm_stream_retry`` 策略退避后**整步重发**同一 request —— 此刻
        step 尚未写回 session，重发状态安全；已投递下游的半截内容由
        ``LLMStreamRetrying`` 事件 + :meth:`on_llm_stream_retry` 负责复位。
        未配置策略（``None``）= 维持旧行为，失败即上抛。``CancelledError``
        原样上抛，绝不重试。

        **单次尝试的流消费另开 :meth:`consume_stream` 一层**：产品层要改的历来只是
        「一个 chunk 怎么消费」（取消探测时机、事件改写），退避重发的编排则该只有
        一份 —— 覆写整个 stream_llm 会把重试悄悄整个吃掉。
        """
        request = await self.build_request()
        policy = self.runtime.llm_stream_retry
        attempt = 0
        while True:
            attempt += 1
            acc = StreamAccumulator()
            self.stream_acc = acc
            try:
                if not await self.consume_stream(request, acc):
                    return False               # 不再消费上游，尽早松开连接
            except asyncio.CancelledError:
                raise
            except Exception as e:                  # noqa: BLE001 —— 可重试者退避后整步重发
                if (
                    policy is None
                    or attempt >= policy.max_attempts
                    or not policy.retriable(e)
                ):
                    raise
                backoff = policy.backoffs[min(attempt - 1, len(policy.backoffs) - 1)]
                logger.warning(
                    "llm stream failed mid-way, retrying attempt=%d/%d backoff=%.1fs "
                    "partial_len=%d exc=%s: %s",
                    attempt, policy.max_attempts, backoff, len(acc.text),
                    type(e).__name__, str(e)[:200],
                )
                await self.emit(_ev.LLMStreamRetrying(
                    attempt=attempt,
                    max_attempts=policy.max_attempts,
                    backoff_s=backoff,
                    partial_len=len(acc.text),
                    exc_type=type(e).__name__,
                ))
                await self.on_llm_stream_retry(attempt, e, acc.text)
                await asyncio.sleep(backoff)
                if self.run is not None and self.run.stop_requested:  # pyright: ignore[reportUnnecessaryComparison] —— self.run 类型恒非 None，防御性保留
                    return False
                continue
            self.assistant_text = acc.text
            self.reasoning_text = acc.reasoning
            self.tool_calls = acc.tool_calls()
            await self.on_stream_end()
            return True

    async def consume_stream(self, request: Dict[str, Any], acc: Any) -> bool:
        """一次尝试：发出 request、消费整条流、chunk 喂给 ``acc``。

        返回 ``False`` = 中途被打断（stream_llm 据此直接收工，不重试）。异常照常
        上抛给 stream_llm 的重试编排判定。产品层覆写此处调整消费细节（取消探测时机、
        事件改写），重试循环仍归框架。
        """
        stream = await self.runtime.llm.acompletion(**request)  # pyright: ignore[reportOptionalMemberAccess] —— 未配置 llm 时的空指针属于产品层配置错误，交由调用方感知
        async for chunk in stream:
            await self.on_chunk(chunk)
            if self.run.stop_requested:        # 先消费再探测：末 chunk 上的 usage / finish_reason 不丢
                return False
            for event in acc.feed(chunk):
                event = await self.on_event(event)
                if event is not None:
                    await self.emit(event)
        return True

    async def on_llm_stream_retry(
        self, attempt: int, exc: BaseException, partial_text: str,
    ) -> None:
        """流中途失败即将整步重发（默认无操作）。

        产品层在此复位半截下游状态：已累积的正文、TTS 喂流、本步 usage /
        finish_reason —— 重发的流会从零重新产出本步内容。客户端侧的复位由
        ``LLMStreamRetrying`` 事件经 wire 层送达（产品层在 to_sse 映射该事件）。
        """

    async def handle_tool_call(self, index: int, call: Any) -> bool:
        """一次工具调用：门禁 → 执行（流式）→ 交互 → 整形 → 写回。

        返回 ``False`` 表示**这一轮挂起了**（停在等用户拍板处），调用方应就此收尾。
        ``ToolCallReady`` 已由 :meth:`run_step` 对整批调用先行通告，这里不再发。
        """
        gate = await self.before_tool(call)
        if gate.action is ToolAction.SUSPEND:
            self.suspend_marker = dict(gate.marker)
            await self.emit(_ev.Suspended(gate.marker))
            return False
        if gate.action is ToolAction.DENY:
            result = gate.result
        else:
            call = gate.effective_call or call
            await self.emit(_ev.ToolExecuting(index))
            await self.on_tool_executing(call, index)
            result = await self._execute_streaming(call, index)

            # 工具可能并未给出终态，而是「要一个人来定夺」；产品层可在 on_interaction_request 里
            # 把它换成普通结果（如改为原地等待），换了就不挂起。
            if isinstance(result, InteractionRequest):
                result = await self.on_interaction_request(call, index, result)
            if isinstance(result, InteractionRequest):
                return await self.suspend_for(call, index, result)
            interaction = await self.after_execute(call, result, index)
            if interaction.kind is InteractionKind.SUSPEND:
                self.suspend_marker = dict(interaction.marker)
                tcid = str(self.suspend_marker.get("tool_call_id") or getattr(call, "id", "") or "")
                if tcid:
                    self.session.truncate_tool_calls_after(tcid)
                await self.emit(_ev.Suspended(self.suspend_marker))
                return False
            if interaction.kind is InteractionKind.WAIT:
                result = await self._await_interaction(interaction, result)
            elif interaction.result is not UNSET:
                result = interaction.result

        result = await self.after_tool(call, result)

        message = await self.build_tool_message(call, result)
        if message is not None:
            self.session.append(message)
        ok = not (isinstance(result, dict) and cast(Dict[str, Any], result).get("error"))
        await self.emit(_ev.ToolResult(index, call.function.name, result, ok=ok))
        await self.on_tool_result(call, result, index)
        return True

    async def _execute_streaming(self, call: Any, index: int) -> Any:
        """执行一次调用，执行期间工具经 ``stream_sink`` 推出的增量逐条以 ``ToolResultDelta`` 发出。

        执行放在独立 task 里、主协程守着队列转发：工具是否流式由它自己决定（不推增量就只有结果），
        循环不需要区分两种工具。工具抛异常不炸整轮，折成 ``{"error": …}`` 交回模型。
        """
        queue: "asyncio.Queue[Any]" = asyncio.Queue()
        end = object()

        async def _run() -> Any:
            try:
                return await self.execute_tool(call, stream_sink=queue.put_nowait)
            finally:
                queue.put_nowait(end)

        task = asyncio.create_task(_run())
        while True:
            delta = await queue.get()
            if delta is end:
                break
            await self.emit(_ev.ToolResultDelta(index, delta))
        try:
            return await task
        except Exception as e:                      # noqa: BLE001 —— 工具失败不该炸整轮
            logger.exception("tool %s failed", call.function.name)
            return {"error": str(e)}

    async def on_interaction_request(self, call: Any, index: int, req: InteractionRequest) -> Any:
        """工具要问人，挂起之前。覆写点：原样返回就挂起；返回别的东西就当作这次调用的结果继续
        （如产品层决定这类提问不挂起而是原地等）。"""
        return req

    async def _await_interaction(self, interaction: Interaction, result: Any) -> Any:
        """原地等用户回应：期间产出的事件照发（心跳帧），拿到结果即替换。"""
        resolved = result
        if interaction.waiter is None:
            return resolved  # 理论不可达：调用方仅在 kind is WAIT 时进这里，而 WAIT 恒带 waiter
        async for event, value in interaction.waiter:
            if event is not None:
                await self.emit(event)
            if value is not UNSET:
                resolved = value
        return resolved

    # ── 覆写点 ───────────────────────────────────────────────────────────────

    async def plan_step(self) -> StepPlan:
        """本步怎么开始：调 LLM（常态）/ 直接派发已有调用 / 就此结束。

        「直接派发」用于两类情形，它们的共同点是**本步没有让模型说话的必要**：

        * **恢复** —— 上一轮已把 tool_calls 发出去了（进程重启、挂起续起），
          要接着派发；再调一次 LLM 会让模型重复请求同一批工具。
        * **桥接** —— 产品替 agent 直接注入一次调用（如把子 agent 抛回的问题
          原样转呈给用户）。

        另一类情形是「续起」：本轮是用户对挂起交互的回应（``Contributor.ANSWER``），首步先把
        回应注入成工具结果（:meth:`apply_answer`），再让模型看着它继续；没有可应用的待答交互
        就直接收束，不调模型。
        """
        if self.step == 0 and self.query is not None and self.query.by is Contributor.ANSWER:
            if not await self.apply_answer():
                return StepPlan.finish("no_pending_interaction")
        resumed = self.resume_dispatch_plan()
        if resumed is not None:
            return resumed
        return StepPlan.call_llm()

    def resume_dispatch_plan(self, messages: Optional[List[Dict[str, Any]]] = None) -> Optional[StepPlan]:
        """重启续派：上一进程把 tool_calls 派出去了、结果没收齐 → 本步直接再派那批，不问模型。

        判据两条同时成立：历史尾条是带 ``tool_calls`` 的 assistant，且 store 里还有这个 run
        的派发登记（:meth:`record_dispatches` 写、:meth:`settle_dispatches` 清）。命中后
        把登记按 tool_call_id 挂到 :attr:`resuming`，执行器经 ``ToolContext.resume_of`` 取回
        当时的派发事实（远端任务号等）复用、不重发。只在首步判；``messages`` 可指定另一份
        历史视图（默认会话历史）。不命中返回 None。

        必须排在 ANSWER 续起之后：挂起轮尾部同样是悬空的 assistant.tool_calls，若登记
        还在，先按续派处理会把「问人」再派一遍。
        """
        if self.step != 0:
            return None
        store = self.runtime.run_store
        reader = getattr(store, "pending_dispatches", None)
        if store is None or reader is None:
            return None
        history = messages if messages is not None else self.messages
        tail = history[-1] if history else None
        if not isinstance(tail, dict) or tail.get("role") != "assistant":
            return None
        raw_calls = tail.get("tool_calls")
        if not isinstance(raw_calls, list) or not raw_calls:
            return None
        try:
            records: Dict[str, Dict[str, Any]] = dict(reader(self.run.id) or {})
        except Exception:
            logger.warning("pending_dispatches failed run=%s (no resume)", self.run.id, exc_info=True)
            return None
        if not records:
            return None
        calls = [tool_call_from_dict(cast(Dict[str, Any], tc)) for tc in cast(List[Any], raw_calls) if isinstance(tc, dict)]
        if not calls:
            return None
        self.resuming = {
            str(getattr(c, "id", "") or ""): dict(records.get(str(getattr(c, "id", "") or ""), {}))
            for c in calls
        }
        logger.info("resume dispatch: run=%s re-dispatching %d call(s) without LLM", self.run.id, len(calls))
        return StepPlan.dispatch(calls)

    async def before_dispatch(self) -> None:
        """派发前落库（默认 :meth:`persist`）。带 tool_calls 的 assistant 轮必须先于工具执行
        进存储 —— 否则进程死在工具期间，重启后历史里没有这一步，续派无从谈起。
        续派步本身不重复落（那条尾条就是从存储里读出来的）。产品层的落库另有一套时在此覆写。"""
        if self.resuming:
            return
        await self.persist()

    def record_dispatches(self) -> None:
        """把本步这批调用登记为「已派未收」（store 支持时）。续派步不重登：记录还在。"""
        if self.resuming or not self.tool_calls:
            return
        recorder = getattr(self.runtime.run_store, "record_dispatch", None)
        if recorder is None:
            return
        now = time.time()
        for call in self.tool_calls:
            tcid = str(getattr(call, "id", "") or "")
            if not tcid:
                continue
            try:
                recorder(self.run.id, tcid, {"tool_name": call.function.name, "dispatched_at": now})
            except Exception:
                logger.warning("record_dispatch failed run=%s call=%s", self.run.id, tcid, exc_info=True)

    def settle_dispatches(self) -> None:
        """本步工具全部收齐：清派发登记、退出续派态。:meth:`on_step_end` 默认调；覆写了
        on_step_end 又不调 super 的产品层要自己调，否则下次重启会把收齐的那批再派一遍。"""
        had_calls = bool(self.tool_calls)
        self.resuming = {}
        if not had_calls:
            return
        clearer = getattr(self.runtime.run_store, "clear_dispatches", None)
        if clearer is None:
            return
        try:
            clearer(self.run.id)
        except Exception:
            logger.warning("clear_dispatches failed run=%s", self.run.id, exc_info=True)

    async def prepare_dispatch(self, tool_calls: List[Any]) -> Optional[List[Any]]:
        """派发前改写整个调用列表（增删换序）。返回 ``None`` 表示照原样派发。

        粒度是**列表**而非单个调用，因为真实需求是「在这批前面插一个」「按依赖
        重排」这类整体操作 —— 例如模型请求了某个未开包的工具时，先替它插一次
        「打开工具包」。``before_tool`` 的单调用粒度表达不了。
        """
        return None

    async def on_stream_end(self) -> None:
        """一次 LLM 流结束，**assistant 消息尚未组装**。

        本步的用量记账、耗时统计、要挂到消息上的调用元信息都在这一刻算 ——
        它们依赖流里累积的东西（usage、finish_reason），又必须早于消息成型。
        """
        return None

    async def suspend_for(self, call: Any, index: int, req: InteractionRequest) -> bool:
        """工具要问人：记标记、截尾、发「请回应」与 Suspended，本轮挂起（返回 False 供
        :meth:`handle_tool_call` 直接 return；覆写了 handle_tool_call 的产品层在同一位置调它）。"""
        tcid = str(getattr(call, "id", "") or "")
        marker = self.interaction_marker(call, index, req)
        self.suspend_marker = marker
        if tcid:
            cut_at = self.session.truncate_tool_calls_after(tcid)
            if cut_at is not None:
                await self.persist_message(cut_at)
        self.runtime.mark_session_suspended(self.session, marker)
        await self.on_interaction_requested(req, call, index)
        await self.emit(_ev.InteractionRequested(
            kind=req.kind, index=index, tool_name=call.function.name, tool_call_id=tcid, payload=dict(req.payload),
        ))
        await self.emit(_ev.Suspended(marker))
        return False

    def interaction_marker(self, call: Any, index: int, req: InteractionRequest) -> Dict[str, Any]:
        """挂起标记的内容（会话 meta 里的待答交互）。覆写点：产品层可多记几个字段。"""
        return {
            "kind": req.kind,
            "tool_call_id": str(getattr(call, "id", "") or ""),
            "tool_name": call.function.name,
            "index": index,
            "payload": dict(req.payload),
            "run_id": self.run.id,       # 归属：别的 run 收束时的守卫清除据此判断"那轮还活着"而不动它
            "created_at": datetime.now().isoformat(),
        }

    async def on_interaction_requested(self, req: InteractionRequest, call: Any, index: int) -> None:
        """有工具要问人了（挂起之前）。覆写点：推送通知、旁路记录……默认什么都不做。"""
        return None

    async def resolve_interaction(self, pending: Dict[str, Any], query: Query) -> Any:
        """把用户的回应翻成挂起那次调用的**工具结果**。覆写点。

        ``pending`` 是会话上的待答交互（``interaction_marker`` 记的），``query`` 是这轮的
        ``Contributor.ANSWER`` 贡献。返回 None 表示"还没法定"（回应缺失）→ 本轮不调模型直接收束。
        默认：把 ``query.content`` 原样当 answers。产品层按 ``pending["kind"]`` 分派：问答 / 确认 /
        授权各自怎么变成结果（确认通过可能还要真的把那次调用执行掉）。
        """
        if query.content is None or (isinstance(query.content, str) and not query.content.strip()):
            return None
        return {"status": "answered", "answers": query.content}

    async def apply_answer(self) -> bool:
        """续起：把 ``Contributor.ANSWER`` 贡献注入成挂起调用的工具结果，清挂起标记，落库，
        发 :class:`InteractionResolved`。返回是否注入（False = 没有可应用的待答交互）。"""
        query = self.query
        if query is None or query.by is not Contributor.ANSWER:
            return False
        pending = self.session.pending_interaction
        if not pending:
            return False
        tcid = str(pending.get("tool_call_id") or "")
        if not tcid or self.session.has_tool_result(tcid):
            return False                                   # 已应答过（幂等）
        result = await self.resolve_interaction(pending, query)
        if result is None:
            return False
        tool_name = str(pending.get("tool_name") or "")
        if not self.session.has_tool_call(tcid):
            # 挂起调用不在当前历史里（被后续改写 / 解密丢失）：补一条合成 assistant 调用，让紧随其后的
            # 工具结果成对有效，否则悬空的 tool 结果会被丢弃、模型拿不到答案。
            self.session.append({
                "role": "assistant", "content": None,
                "tool_calls": [{"id": tcid, "type": "function", "function": {"name": tool_name, "arguments": "{}"}}],
            })
        self.session.append({
            "role": "tool", "tool_call_id": tcid,
            "content": json.dumps(result, ensure_ascii=False) if not isinstance(result, str) else result,
        })
        self.session.clear_pending_interaction()
        self.runtime.clear_session_suspended(
            self.session.session_id, owner_id=self.session.owner_id, reason="answered",
        )
        await self.persist()
        await self.emit(_ev.InteractionResolved(
            kind=str(pending.get("kind") or ""), tool_name=tool_name, tool_call_id=tcid, result=result,
        ))
        return True

    async def after_execute(self, call: Any, result: Any, index: int) -> Interaction:
        """工具跑完，但结果可能不是终态 —— 要不要停下等人拍板。

        默认继续。产品在此表达「挂起」或「原地等待」，见 :class:`Interaction`。
        """
        return Interaction.proceed()

    async def on_tool_executing(self, call: Any, index: int) -> None:
        """工具即将执行 —— 产品在此发自己的开始帧。"""
        return None

    async def on_tool_result(self, call: Any, result: Any, index: int) -> None:
        """工具结果已落 —— 产品在此发结束帧 / 联动帧（如界面布局变化）。"""
        return None

    async def on_loop_start(self) -> None:
        """这一轮开始（第一步之前）—— 产品在此发入口帧。"""
        return None

    async def on_loop_end(self) -> None:
        """这一轮正常收束、终帧 ``LoopFinished`` 之前 —— 产品在此发收尾帧（如用量
        汇总）。仅在 ``should_continue`` 判定收束时调用；挂起 / 打断
        提前退出不经此。"""
        return None

    async def on_step_end(self) -> None:
        """本步全部工具跑完。

        **基类已带实现**：落库 + 通知历史变更 + 清派发登记。产品覆写时记得
        ``await super()``，否则会丢掉这三件事 —— 或者只覆写下面那两个更小的方法，更安全。
        """
        await self.persist()
        await self.notify_history_changed()
        self.settle_dispatches()

    async def persist_message(self, index: int) -> None:
        """就地改了历史中段的某一条（如挂起截尾）→ 只重写那一条。``persist`` 的差异同步
        只看条数与末条，中段改动必须由改动者当场落库。"""
        database = self.runtime.database
        replace = getattr(database, "replace_message", None)   # 协议里的可选方法
        if database is None or replace is None or not (0 <= index < len(self.session.messages)):
            return
        try:
            await asyncio.to_thread(
                replace, self.session.session_id, index, self.session.messages[index],
                owner_id=self.session.owner_id, keys=self.keys,
            )
        except Exception:
            logger.exception("persist_message failed session=%s index=%s", self.session.session_id, index)

    async def persist(self) -> None:
        """把会话同步到 database。**只写差异**（追加几条就写那几条）。

        为什么是框架默认而非产品自选：一轮跑十步、第八步崩了不该丢掉前七步 ——
        这是服务型 agent 的正确性底线，不是可选特性。
        """
        database = self.runtime.database
        if database is None:
            return
        try:
            # 落库可能是加密后端上的重活：框架负责丢线程池，不卡事件循环。
            await asyncio.to_thread(sync_session, database, self.session, keys=self.keys)
        except Exception:
            logger.exception("persist failed session=%s", self.session.session_id)

    async def notify_history_changed(self) -> None:
        """告诉客户端「历史变了，修订号 N」。

        事件流描述的是 agent 做了什么，不等于历史现在长什么样：中途注入的元消息、
        上下文压缩、工具结果写回都不在事件流里。没有这个信号，重连的客户端无从
        判断自己是否已经脱节。
        """
        self.revision += 1
        await self.emit(_ev.HistoryChanged(self.revision, message_count=len(self.session)))

    async def pending_input(self) -> List[Dict[str, Any]]:
        """收束点上有没有新输入到达（deliver="turn" 的插话 + 未及投递的 "step"）。

        典型来源：用户在 agent 干活时又发了一条、后台任务跑完了、webhook 到了。
        默认轮询 ``runtime.inbox``（见 :mod:`flops_agent.seams.inbox`）；产品层注入
        自己的 Inbox 实现（或覆写本方法）即可获得「不结束、接着跑」的行为，
        无需自己实现续跑。
        """
        return list(await self.runtime.inbox.poll(self.session, "turn") or [])

    async def pending_step_input(self) -> List[Dict[str, Any]]:
        """最近的循环间隔点上有没有插话到达（deliver="step"）。

        由 ``run_step`` 在本步工具全部跑完、下次调模型之前轮询；返回的消息被
        **原样 append** 进会话（绝不补造 assistant 轮 —— 两种边界上历史本就完整），
        模型下一步即见。默认轮询 ``runtime.inbox``。
        """
        return list(await self.runtime.inbox.poll(self.session, "step") or [])

    def append_arrivals(self, arrived: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """把到达的插话原样落进历史（补消息 id，不造任何别的轮次）。"""
        for message in arrived or []:
            message.setdefault(self.session.id_field, f"msg_{uuid.uuid4().hex[:12]}")
            self.session.append(message)
        return arrived or []

    async def on_cancelled(self) -> None:
        """被打断后的收尾 —— 补打断标记、落库。在终止事件发出之前调用。"""
        return None

    async def on_run_end(self, status: RunStatus) -> None:
        """这一轮**彻底结束之后**（``run.finish`` 已落终态、订阅者已唤醒、会话标记已清）——
        释放只属于本轮的资源：进程内密钥登记、每轮的客户端句柄……
        任务被取消时也会调（在把 CancelledError 上抛之前）；``finish`` 自己再被取消则不调。
        与 :meth:`finalize` 的分工：finalize 在 finish **之前**（还能落库、发帧），
        本钩子在 finish **之后**（什么都发不出去了，只做释放）。"""
        return None

    def describe_error(self, exc: BaseException) -> str:
        """把这一轮的失败翻成**给用户看的文案**（``Error`` 事件的 message）。覆写点。

        默认是异常原文。产品通常按供应商 / 模型归类成可读提示（额度用尽、模型不存在、
        上下文超长……），别把堆栈或内部标识直接给用户。只翻文案，不改终态。
        在 ``finalize`` **之前**调（``drive`` 的 except 里），产品可顺手记下文案供 finalize 用（如失败推送）。
        """
        return str(exc) or type(exc).__name__

    async def accept_query(self) -> None:
        """把这次的贡献落进历史。空 Query（或没有 Query）= 从现状接着跑。"""
        if self.query is None or self.query.is_empty:
            return
        if self.query.by is Contributor.ANSWER:
            return              # 回应不是一句话：它在 plan_step 里变成挂起调用的工具结果
        self.session.append({"role": "user", "content": self.query.content})

    async def project_messages(self) -> List[Dict[str, Any]]:
        """历史 → 这次要发出去的消息（**读时投影**）。默认恒等：历史即 wire。

        为什么单独一层：**存下来的历史与发出去的消息不是一回事**。一场长对话里，
        早期区段可能已被总结成一条摘要、旧的工具结果该按新旧分级裁剪、图片只留最近
        几张、思考内容要按各家 provider 的 wire 格式改写。这些都是「读的时候」算出来
        的，不该写回历史 —— 历史是事实，投影是这一次要说的话。

        **每次组装请求都调**，所以它必须是纯函数：同样的会话算出同样的结果，随便重算。
        代价是每步一次计算，实测两千条消息的会话在几十毫秒量级，相对一次 LLM 往返
        可以忽略；换来的是**投影永远跟得上历史** —— 增量维护一份平行列表的做法，
        每个往历史追加的地方都得记得同步追加，漏一处就静默错位（真实事故：续起把
        工具结果注入历史后没同步投影，wire 里那个调用悬空，模型误判「已取消」）。

        产品覆写它接自己的压缩 / 裁剪实现；重活记得丢 ``asyncio.to_thread``。
        """
        return self.messages

    async def build_request(self) -> Dict[str, Any]:
        """历史 + 工具 + 身份 → LLM 请求参数。

        本方法只管**装配请求**：有哪些字段、谁的优先级高、system 放在哪。发出去的
        消息由 :meth:`project_messages` 现算（历史 ≠ wire）；system 的**内容**怎么
        组织在 :meth:`build_system_prompt`。Runner 从 Agent **读**（persona / recall /
        tools / model）再写进请求；Agent 不知道请求长什么样。
        """
        messages = await self.project_messages()
        request: Dict[str, Any] = {"messages": messages, "stream": True}
        tools = self.visible_tools()
        if tools:
            request["tools"] = tools
        if self.runtime.model:
            request["model"] = self.runtime.model
        request.update(self.runtime.completion_kwargs)
        agent = self.agent
        if agent is not None:
            # 身份最后写：要能覆盖 runtime 的默认模型，system 放最前。
            agent_soul = await agent.persona(self.session, query=self.query)
            agent_memory = await agent.recall(self.session, query=self.query)
            system = self.build_system_prompt(agent_soul, agent_memory)
            if system.strip():
                request["messages"] = _with_system(messages, system)
            if agent.model:
                request["model"] = agent.model
        # 静默救回的注入放最后一道 —— 它必须落在身份之后，
        # 否则重排 messages 会把引导挤掉。
        return self.apply_reply_rescue(request)

    def available_capabilities(self) -> Set[str]:
        """产品层此刻具备的能力标签（覆写点，默认空集）。与注册表里包 / 工具的 ``requires`` 与
        ``hidden_when`` 对表，决定本步哪些工具可见：如执行端在线时给 ``"executor:online"``
        及其能力位；模型自己能看图时给 ``"model:vision"``。标签语义由产品层自定，框架只做集合运算。"""
        return set()

    def visible_tools(self) -> List[Dict[str, Any]]:
        """本步模型能看到的工具（litellm 格式）。覆写点，默认 = 根导航 + 会话有效已开包里的工具，
        经注册表按能力标签过滤（:meth:`ToolRegistry.visible_tools`）。产品层要对某个工具做投影
        （按能力裁字段）可覆写：先 ``super()`` 再改。"""
        domains = ["/tools"] + self.session.effective_packages
        return self.runtime.registry.visible_tools(domains, self.available_capabilities())

    def build_system_prompt(self, agent_soul: str, agent_memory: str) -> str:
        """把身份文本组织成 system 的**内容**。覆写点。

        「system 怎么组织」与 :meth:`build_request` 的「请求怎么装配」不是一层，
        所以单独成方法。各段先进列表，结尾统一连接；子类可增段、删段、换连接符。
        """
        system_prompt: List[str] = []

        # 人设：来自 Agent.persona（默认 = instructions），如「你是一个严谨的助手…」。
        # 人设随会话变的产品覆写 Agent.persona()，不是改这里。空串跳过。
        if agent_soul.strip():
            system_prompt.append(agent_soul.strip())

        # 记忆：来自 Agent.recall（Memory seam），如「用户叫小明，偏好 Python…」。
        # 放人设之后 —— 倒过来的话，后写的人设像在纠正刚读到的记忆。读失败已降级为空串。
        if agent_memory.strip():
            system_prompt.append(agent_memory.strip())

        # 产品常加的段（覆写本方法，在合适位置 append 即可）：平台规则（静态常量）、
        # 工具简报（由 visible_tools 派生）、运行时事实（日期/设备/开着的包，每步变，
        # 一般放最后）。连接符也在这里改；改完同步 golden 之类的字节锁测试。
        return "\n\n".join(system_prompt)

    async def on_chunk(self, chunk: Any) -> None:
        """原始 chunk。usage / finish_reason / 供应商私有字段只在这里可见 ——
        它们进不了类型化的事件流，需要本覆写点才能拿到。"""
        usage = getattr(chunk, "usage", None)
        if usage is not None:
            self.usage = usage
        choices = getattr(chunk, "choices", None)
        if choices and getattr(choices[0], "finish_reason", None):
            self.finish_reason = choices[0].finish_reason

    async def on_event(self, event: Any) -> Any:
        """解析出的事件即将投递。返回 ``None`` 可吞掉它，也可换成别的事件。"""
        return event

    async def build_reply(self) -> Optional[Dict[str, Any]]:
        """流结束 → 组装 assistant 消息。返回 ``None`` 表示本步不落 assistant 轮。

        **续写与新起一轮的分别在这里体现**：尾条若是「未完的助手回复」，就该接着
        它写而不是新增一条 —— 见 :attr:`Session.ends_with_open_reply`。
        """
        if not self.assistant_text and not self.reasoning_text and not self.tool_calls:
            return None
        if self.session.ends_with_open_reply and not self.tool_calls:
            tail = self.session.last
            if tail is None:
                return None  # 理论不可达：ends_with_open_reply 为真时 messages 必非空
            tail["content"] = (tail.get("content") or "") + (self.assistant_text or "")
            if self.reasoning_text:
                tail["reasoning_content"] = self.reasoning_text
            return None                              # 就地续写，不新增消息
        message: Dict[str, Any] = {"role": "assistant", "content": self.assistant_text or ""}
        if self.reasoning_text:
            message["reasoning_content"] = self.reasoning_text
        if self.tool_calls:
            message["tool_calls"] = [tool_call_to_openai(tc) for tc in self.tool_calls]
        message.setdefault(self.session.id_field, f"msg_{uuid.uuid4().hex[:12]}")
        return message

    # ── 静默救回：只思考不说话的收束步 ──────────────────────────────────────
    #
    # 开放 reasoning 通道的模型（DeepSeek / Qwen / Kimi 一系）有一种已知失效
    # 模式：把整段回复写在思考通道里，正文一个 token 都不吐就正常 stop。落库
    # 就是一条 content 空、无 tool_calls 的 assistant 轮 —— 用户体感为「只思考
    # 不说话」。业界共识是当作瞬时故障带引导重试一次（prefill 续写 / 尾部
    # system 提示），把思考直接晾成正文只作最后兜底。框架在这里实现前者；
    # 三个方法 + 一个能力钩子，产品层覆写了 build_request 的记得在自己的出口
    # 过一遍 apply_reply_rescue。

    def reply_rescue_plan(self) -> Optional[Dict[str, Any]]:
        """静默步用哪条通道救回。返回 ``None`` = 尾部 system 提示兜底
        （任何 OpenAI 兼容供应商都吃）。支持 prefill 的供应商返回 plan dict
        走续写通道，成功率更高：

        * ``{"mode": "reasoning_prefill", "flag": {...}}`` —— 把原思考原样放回、
          末尾追加引导句，让模型顺着思考直接写正文（vLLM / 自托管等能预填
          思考通道的形态）。
        * ``{"mode": "content_prefill", "flag": {...}}`` —— 正文预填一个开头
          （默认「好的，」），强制模型进入回答阶段续写（DeepSeek beta 的
          chat prefix completion、dashscope 的 partial 模式等）。

        ``flag`` 是「这条 assistant 是前缀、请续写」的供应商私有标记，原样并进
        该消息（DeepSeek 为 ``{"prefix": True}``，dashscope 为 ``{"partial": True}``）。
        可选 ``prefix_text`` / ``cue`` 覆盖默认文案；可选 ``overrides`` 在救回步
        整体并进请求 kwargs（如 DeepSeek prefix completion 要切 beta 端点：
        ``{"overrides": {"api_base": "https://api.deepseek.com/beta"}}``）。

        prefill 通道的救回步默认**不带 tools**（``drop_tools=True`` 可覆盖）：
        救回步的唯一目的是把正文说出来，且 DeepSeek 的 prefix 与 function call
        互斥（连历史里出现 tool_calls 都 400 —— 能力声明方要自查 wire 历史，
        含工具轮的对话返回 None 走 system 兜底）。

        按模型选通道的产品覆写本方法；默认读 ``runtime.reply_rescue_plan``
        静态配置。引导也救不回的最后兜底（思考提升为正文）在
        :meth:`absorb_reply_rescue`，不在通道选择里。
        """
        return self.runtime.reply_rescue_plan

    def arm_reply_rescue(self) -> bool:
        """流刚结束：这一步是不是「只思考不说话」，是则武装救回、本步不落轮。

        检测三条件：无 tool_calls、正文空、思考非空。命中则这条空 assistant
        **不进历史**（杜绝僵尸空轮），loop 直接追加一步重发。**彻底空响应**
        （连思考都没有）不归本机制管 —— 那是供应商故障，注入引导救不回不存在
        的内容，交给产品层的错误处理。

        次数上限 ``runtime.silent_reply_max_rescues``（默认 1）挡死循环；
        ``runtime.rescue_silent_reply=False`` 整体关断。
        """
        if not self.runtime.rescue_silent_reply:
            return False
        if self.reply_rescue_attempts >= self.runtime.silent_reply_max_rescues:
            return False
        if self.tool_calls or (self.assistant_text or "").strip():
            return False
        if not (self.reasoning_text or "").strip():
            return False
        plan = dict(self.reply_rescue_plan() or {})
        self.reply_rescue_attempts += 1
        _mode = plan.get("mode") or "system_nudge"
        self.reply_rescue = {
            "reasoning": self.reasoning_text,
            "mode": _mode,
            "drop_tools": bool(plan.get(
                "drop_tools", _mode in ("content_prefill", "reasoning_prefill")
            )),
            "flag": dict(plan.get("flag") or {}),
            "prefix_text": plan.get("prefix_text") or SILENT_REPLY_CONTENT_PREFIX,
            "cue": plan.get("cue") or SILENT_REPLY_REASONING_CUE,
            "overrides": dict(plan.get("overrides") or {}),
            "applied": False,
        }
        logger.info(
            "silent reply: rescue armed run=%s step=%s mode=%s attempt=%d",
            self.run.id, self.step, self.reply_rescue["mode"], self.reply_rescue_attempts,
        )
        return True

    def apply_reply_rescue(self, request: Dict[str, Any]) -> Dict[str, Any]:
        """把在途的救回注入这次 LLM 请求（wire-only，绝不写进历史）。

        框架 ``build_request`` 的最后一道；产品覆写了 build_request 的，也要在
        自己的出口（wire 整形之后）过一遍本方法。
        """
        rescue = self.reply_rescue
        if rescue is None:
            return request
        rescue["applied"] = True
        messages = list(request.get("messages") or [])
        mode = rescue["mode"]
        if mode == "reasoning_prefill":
            prefix: Dict[str, Any] = {
                "role": "assistant",
                "content": "",
                "reasoning_content": rescue["reasoning"].rstrip() + "\n\n" + rescue["cue"],
            }
            prefix.update(rescue["flag"])
            messages.append(prefix)
        elif mode == "content_prefill":
            prefix = {"role": "assistant", "content": rescue["prefix_text"]}
            prefix.update(rescue["flag"])
            messages.append(prefix)
        else:
            messages.append({
                "role": "system",
                "content": SILENT_REPLY_NUDGE_TEMPLATE.format(
                    reasoning=rescue["reasoning"].rstrip()
                ),
            })
        request = dict(request)
        request["messages"] = messages
        if rescue["drop_tools"]:
            request.pop("tools", None)
        if rescue["overrides"]:
            request.update(rescue["overrides"])
        return request

    def absorb_reply_rescue(self) -> None:
        """救回步的流结束：把被救回的原思考合并回本步产出，随后正常落轮。

        * 原思考放最前 —— 它是这条回复真正的思考过程，不因救回而丢失；
        * ``content_prefill`` 的预填开头拼回正文（供应商只回续写部分）；
        * 救回步转头调了工具也合法，合并思考后照常走；
        * **救回步仍只思考** —— 引导都拉不回（生产实测 v4-flash 会无视 system
          引导、第二步继续全写思考通道），把最新那段思考**提升为正文**：这种
          失效模式下它就是模型想对用户说的话，晾出来远胜沉默。这是最后兜底；
          模型的思考行为全程未被干预，原思考仍留在思考通道。
        """
        rescue, self.reply_rescue = self.reply_rescue, None
        if rescue is None or not rescue.get("applied"):
            return
        if rescue["mode"] == "content_prefill" and (self.assistant_text or "").strip():
            self.assistant_text = rescue["prefix_text"] + self.assistant_text
        new_reasoning = self.reasoning_text if (self.reasoning_text or "").strip() else ""
        if new_reasoning and not self.tool_calls and not (self.assistant_text or "").strip():
            # 思考提升为正文：正文取救回步的思考（对用户而言就是回复本身），
            # 思考通道保留武装时救回的原思考，两边不重复。
            self.assistant_text = new_reasoning.strip()
            self.reasoning_text = rescue["reasoning"].rstrip()
            logger.info(
                "silent reply: rescue nudge ignored, promoted reasoning to content "
                "run=%s step=%s", self.run.id, self.step,
            )
            return
        parts = [rescue["reasoning"].rstrip()]
        if rescue["mode"] == "reasoning_prefill":
            parts.append(rescue["cue"])
        if new_reasoning:
            parts.append(new_reasoning)
        self.reasoning_text = "\n\n".join(parts)

    async def before_tool(self, call: Any) -> ToolGate:
        """工具执行前的裁决（:class:`ToolGate`）：放行 / 改写调用 / 拒绝并给替代结果 / 挂起本轮。

        产品在这里做安全审核、参数矫正、权限门禁。默认放行。
        """
        return ToolGate.proceed()

    async def execute_tool(self, call: Any, *, stream_sink: Any = None) -> Any:
        """实际执行一次工具调用。``stream_sink`` 是工具推增量用的回调（框架转成 ``ToolResultDelta``）。"""
        return await self.runtime.executor.execute(call, self.tool_context(call, stream_sink))

    def tool_context(self, call: Any, stream_sink: Any = None) -> Any:
        """构造交给执行器的上下文。产品可在此补自己的维度。"""
        from flops_agent.tools.registry import ToolContext

        tcid = str(getattr(call, "id", "") or "") or None
        return ToolContext(
            user_id=self.session.owner_id,
            conversation_id=self.session.session_id,
            function_name=call.function.name,
            tool_domains=["/tools"] + self.session.effective_packages,
            stream_sink=stream_sink,
            registry=self.runtime.registry,
            session=self.session,
            runtime=self.runtime,
            run_id=self.run.id,
            tool_call_id=tcid,
            resume_of=self.resuming.get(tcid) if tcid else None,
        )

    async def after_tool(self, call: Any, result: Any) -> Any:
        """结果整形。"""
        return result

    async def build_tool_message(self, call: Any, result: Any) -> Optional[Dict[str, Any]]:
        """工具结果 → 写回历史的那条消息。"""
        return {
            "role": "tool",
            "tool_call_id": getattr(call, "id", None),
            "content": result_to_content(result),
            self.session.id_field: f"msg_{uuid.uuid4().hex[:12]}",
        }

    async def should_continue(self) -> bool:
        """还要再来一步吗。

        两种情况继续：这一步调了工具（经典 agent 循环），**或者回合边界上有新输入
        到达**。后者是服务型 agent 的必要行为 —— 用户在 agent 干活时又发了一条，
        不接着处理就得等这轮结束再手动发一次，体验直接掉一档。
        """
        if self.tool_calls:
            return True
        arrived = await self.pending_input()
        if not arrived:
            return False
        self.append_arrivals(arrived)
        await self.persist()
        await self.notify_history_changed()
        return True

    @property
    def agent(self) -> Optional["Agent"]:
        """本轮的身份。会话级优先于 runtime 级 —— 一个进程可以有多个人设。"""
        return getattr(self.session, "agent", None) or self.runtime.agent

    async def finalize(self, status: RunStatus) -> None:
        """收尾。基类默认落库 —— 无论正常结束、被打断还是失败，都不丢进度。

        随后安排记忆更新。**不 await**：那往往是几次 LLM 调用，等它就意味着订阅者
        的流要多等几秒才结束，用户已经读完回复了界面还在转。
        """
        await self.persist()
        agent = self.agent
        if agent is not None and status is RunStatus.DONE:
            # 只在正常结束时更新记忆：被打断/失败的一轮内容不完整，
            # 拿它去蒸馏会把半截事实写进长期记忆。
            agent.schedule_remember(self.session)

    @override
    def __repr__(self) -> str:
        return f"<{type(self).__name__} run={self.run.id} step={self.step}>"


__all__ = ["Runner"]
