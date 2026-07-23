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
字典传来传去 —— 那正是我们要摆脱的东西（历史上是 33 个钩子 + 97 个 scratch 键）。
每轮一个实例后，``self`` 天然就是状态容器，中间状态变成有类型的实例属性。

覆写点按一轮执行的自然顺序排列，每个都有能跑通的默认实现：

======================  ==========================================================
步骤                     职责
======================  ==========================================================
``accept_query()``       把这次的贡献落进历史（无贡献则跳过）
``build_request()``      历史 + 工具 → LLM 请求参数
``on_chunk()``           原始 chunk 到达（usage / finish_reason 等只在这里可见）
``on_event()``           解析出的事件即将投递（可改写或吞掉）
``build_reply()``        流结束 → 组装 assistant 消息
``before_tool()``        工具执行前（放行 / 改写 / 拒绝）
``execute_tool()``       实际执行
``after_tool()``         结果整形
``should_continue()``    还要再来一步吗
``finalize()``           收尾（落库等）
======================  ==========================================================
"""
from __future__ import annotations

import asyncio

import json
import logging
import uuid
from typing import Any, Dict, List, Mapping, Optional

from flops_agent.entities import events as _ev
from flops_agent.seams.database import sync_session
from .execution import Run, RunStatus
from .interaction import UNSET, Interaction, InteractionKind, StepPlan
from .loop import (
    _CallableToolExecutor,
    _normalize_tools,
    _result_to_content,
    _StreamAccumulator,
    _tc_to_openai,
)
from flops_agent.entities.query import Query
from flops_agent.entities.session import Session

logger = logging.getLogger(__name__)


class Runner:
    """一轮执行。默认实现就是一个能跑的朴素 agent 循环。"""

    def __init__(
        self,
        *,
        runtime: Any,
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
        self.suspend_marker: Optional[Dict[str, Any]] = None
        """非空表示这一轮停在了「等用户拍板」处，终态为 ``SUSPENDED``。"""
        self.stopped_reason = ""
        """``plan_step`` 决定就此结束时的原因。"""
        self.revision = 0
        """历史修订号，每次落库自增（随 HistoryChanged 发给客户端）。"""
        self.keys: Optional[Mapping] = None
        """本轮的解密密钥（零知识加密下由请求带入，内核只透传）。"""
        self.context: Any = None
        """宿主的本轮上下文（``Runtime.start(context=…)`` 透传，内核不解释）。"""
        self._schemas, self._fn_map = _normalize_tools(runtime.tools or [])

    # ── 便捷访问 ─────────────────────────────────────────────────────────────

    @property
    def messages(self) -> List[dict]:
        """会话历史。就地追加 —— assistant / tool 轮直接进 session。"""
        return self.session.messages

    async def emit(self, event: Any) -> None:
        """产出一个事件（进 log + 发给在线订阅者）。"""
        await self.run.emit(event)

    # ── 主循环：通常不覆写 ───────────────────────────────────────────────────

    async def drive(self) -> RunStatus:
        """跑完这一轮。由 ``Runtime`` 在后台任务里调用，异常不外泄。"""
        status = RunStatus.DONE
        error: Optional[BaseException] = None
        try:
            await self.accept_query()
            await self.on_loop_start()
            status = await self.loop()
        except Exception as e:                      # noqa: BLE001 —— 终态要落到 Run 上
            logger.exception("runner failed run=%s", self.run.id)
            status, error = RunStatus.FAILED, e
        try:
            await self.finalize(status)
        except Exception:
            logger.exception("runner finalize failed run=%s", self.run.id)
        await self.run.finish(status, error=error)
        # 会话活跃标记撤下（内核单一 owner；带守卫，绝不误删并发新 run 的标记）。
        # 放在 finish 之后：RunStore 已落终态，守卫的判活口径才是准的。
        clear = getattr(self.runtime, "_clear_session_active_run", None)
        if clear is not None:
            clear(self.session, self.run.id)
        # 会话挂起标记（同族）：挂起收束 → 自动补写（宿主没在决策点自己 mark 时的
        # 电池；已 mark 则不覆盖 —— 宿主 payload 更丰）；正常收束 → 守卫清除，
        # 僵尸标记（指向已死 run）由此自愈。
        # 判据用 suspend_marker 而非 status：宿主覆写的 loop() 外壳可能改写返回状态
        # （Flops 的薄壳恒 return DONE —— 词汇对齐欠账，见产品 TODO），marker 是
        # 挂起与否的直接信号，不经外壳之手。
        try:
            if self.suspend_marker is not None:
                if self.suspend_marker and not (self.session.meta or {}).get(
                    self.session.suspended_field
                ):
                    payload = dict(self.suspend_marker)
                    payload.setdefault("run_id", self.run.id)
                    mark = getattr(self.runtime, "mark_session_suspended", None)
                    if mark is not None:
                        mark(self.session, payload)
            else:
                sclear = getattr(self.runtime, "_clear_session_suspended", None)
                if sclear is not None:
                    sclear(self.session, self.run.id)
        except Exception:
            logger.exception("suspend marker lifecycle failed run=%s", self.run.id)
        return status

    async def loop(self) -> RunStatus:
        """步循环：调 LLM → 落 assistant → 分发工具 → 判断是否继续。"""
        max_steps = getattr(self.runtime, "max_steps", -1)
        while True:
            if self.run.stop_requested:
                await self.on_cancelled()
                await self.emit(_ev.Cancelled())
                return RunStatus.STOPPED
            if max_steps >= 0 and self.step >= max_steps:
                await self.emit(_ev.LoopFinished(reason="max_steps"))
                return RunStatus.DONE

            if not await self.run_step():
                # 流式或工具分发途中被打断 —— 不等这一步跑完
                await self.on_cancelled()
                await self.emit(_ev.Cancelled())
                return RunStatus.STOPPED

            if self.suspend_marker is not None:
                return RunStatus.SUSPENDED     # 停在等用户拍板处，等另一次请求续起
            if self.stopped_reason:
                await self.emit(_ev.LoopFinished(reason=self.stopped_reason))
                return RunStatus.DONE

            if not await self.should_continue():
                await self.on_loop_end()
                await self.emit(_ev.LoopFinished(reason="stop"))
                return RunStatus.DONE
            self.step += 1

    async def run_step(self) -> bool:
        """一步：请求 LLM、消费流、落 assistant 轮、分发工具。

        返回 ``False`` 表示中途被打断 —— **打断要逐 chunk 检查**，而不是等到步边界：
        用户按下停止后还硬把这一步跑完（可能几十秒的工具调用），体感上就是没反应。
        """
        self.assistant_text = ""
        self.reasoning_text = ""
        self.tool_calls = []
        self.finish_reason = None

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
        """调 LLM 并消费流。返回 ``False`` 表示中途被打断。"""
        request = await self.build_request()
        stream = await self.runtime.llm.acompletion(**request)

        acc = _StreamAccumulator()
        async for chunk in stream:
            if self.run.stop_requested:
                return False               # 不再消费上游，尽早松开连接
            await self.on_chunk(chunk)
            for event in acc.feed(chunk):
                event = await self.on_event(event)
                if event is not None:
                    await self.emit(event)
        self.assistant_text = acc.text
        self.reasoning_text = acc.reasoning
        self.tool_calls = acc.tool_calls()
        await self.on_stream_end()
        return True

    async def handle_tool_call(self, index: int, call: Any) -> bool:
        """一次工具调用：门禁 → 执行 → 交互 → 整形 → 写回。

        返回 ``False`` 表示**这一轮挂起了**（停在等用户拍板处），调用方应就此收尾。
        """
        await self.emit(_ev.ToolCallReady(index, call.function.name, call.function.arguments))

        allowed, result = await self.before_tool(call)
        if allowed:
            await self.emit(_ev.ToolExecuting(index))
            await self.on_tool_executing(call, index)
            try:
                result = await self.execute_tool(call)
            except Exception as e:                  # noqa: BLE001 —— 工具失败不该炸整轮
                logger.exception("tool %s failed", call.function.name)
                result = {"error": str(e)}

            # 工具可能并未给出终态，而是「要一个人来定夺」
            interaction = await self.after_execute(call, result, index)
            if interaction.kind is InteractionKind.SUSPEND:
                self.suspend_marker = dict(interaction.marker)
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
        ok = not (isinstance(result, dict) and result.get("error"))
        await self.emit(_ev.ToolResult(index, call.function.name, result, ok=ok))
        await self.on_tool_result(call, result, index)
        return True

    async def _await_interaction(self, interaction: Interaction, result: Any) -> Any:
        """原地等用户回应：期间产出的事件照发（心跳帧），拿到结果即替换。"""
        resolved = result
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
        """
        return StepPlan.call_llm()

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
        汇总）。仅在 ``should_continue`` 判定收束时调用；挂起 / 打断 / max_steps
        提前退出不经此。"""
        return None

    async def on_step_end(self) -> None:
        """本步全部工具跑完。

        **基类已带实现**：落库 + 通知历史变更。产品覆写时记得 ``await super()``，
        否则会丢掉这两件事 —— 或者只覆写下面那两个更小的方法，更安全。
        """
        await self.persist()
        await self.notify_history_changed()

    async def persist(self) -> None:
        """把会话同步到 database。**只写差异**（追加几条就写那几条）。

        为什么是内核默认而非产品自选：一轮跑十步、第八步崩了不该丢掉前七步 ——
        这是服务型 agent 的正确性底线，不是可选特性。
        """
        database = getattr(self.runtime, "database", None)
        if database is None:
            return
        try:
            # 落库可能是加密后端上的重活：内核负责丢线程池，不卡事件循环。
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

    async def pending_input(self) -> List[dict]:
        """收束点上有没有新输入到达（deliver="turn" 的插话 + 未及投递的 "step"）。

        典型来源：用户在 agent 干活时又发了一条、后台任务跑完了、webhook 到了。
        默认轮询 ``runtime.inbox``（见 :mod:`flops_agent.seams.inbox`）；宿主注入
        自己的 Inbox 实现（或覆写本方法）即可获得「不结束、接着跑」的行为，
        无需自己实现续跑。
        """
        inbox = getattr(self.runtime, "inbox", None)
        if inbox is None:
            return []
        return list(await inbox.poll(self.session, "turn") or [])

    async def pending_step_input(self) -> List[dict]:
        """最近的循环间隔点上有没有插话到达（deliver="step"）。

        由 ``run_step`` 在本步工具全部跑完、下次调模型之前轮询；返回的消息被
        **原样 append** 进会话（绝不补造 assistant 轮 —— 两种边界上历史本就完整），
        模型下一步即见。默认轮询 ``runtime.inbox``。
        """
        inbox = getattr(self.runtime, "inbox", None)
        if inbox is None:
            return []
        return list(await inbox.poll(self.session, "step") or [])

    def append_arrivals(self, arrived: List[dict]) -> List[dict]:
        """把到达的插话原样落进历史（补消息 id，不造任何别的轮次）。"""
        for message in arrived or []:
            message.setdefault(self.session.id_field, f"msg_{uuid.uuid4().hex[:12]}")
            self.session.append(message)
        return arrived or []

    async def on_cancelled(self) -> None:
        """被打断后的收尾 —— 补打断标记、落库。在终止事件发出之前调用。"""
        return None

    async def accept_query(self) -> None:
        """把这次的贡献落进历史。空 Query（或没有 Query）= 从现状接着跑。"""
        if self.query is None or self.query.is_empty:
            return
        self.session.append({"role": "user", "content": self.query.content})

    async def build_request(self) -> Dict[str, Any]:
        """历史 + 工具 → LLM 请求参数。"""
        request: Dict[str, Any] = {"messages": self.messages, "stream": True}
        if self._schemas:
            request["tools"] = self._schemas
        if getattr(self.runtime, "model", None):
            request["model"] = self.runtime.model
        request.update(getattr(self.runtime, "completion_kwargs", None) or {})
        agent = self.agent
        if agent is not None:
            # 身份最后组装：它要能覆盖 runtime 的默认（模型、工具集），
            # 也要能把人设与记忆放到 system 的最前面。
            request = await agent.compose_request(request, session=self.session, query=self.query)
        return request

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

    async def build_reply(self) -> Optional[dict]:
        """流结束 → 组装 assistant 消息。返回 ``None`` 表示本步不落 assistant 轮。

        **续写与新起一轮的分别在这里体现**：尾条若是「未完的助手回复」，就该接着
        它写而不是新增一条 —— 见 :attr:`Session.ends_with_open_reply`。
        """
        if not self.assistant_text and not self.reasoning_text and not self.tool_calls:
            return None
        if self.session.ends_with_open_reply and not self.tool_calls:
            tail = self.session.last
            tail["content"] = (tail.get("content") or "") + (self.assistant_text or "")
            if self.reasoning_text:
                tail["reasoning_content"] = self.reasoning_text
            return None                              # 就地续写，不新增消息
        message: Dict[str, Any] = {"role": "assistant", "content": self.assistant_text or ""}
        if self.reasoning_text:
            message["reasoning_content"] = self.reasoning_text
        if self.tool_calls:
            message["tool_calls"] = [_tc_to_openai(tc) for tc in self.tool_calls]
        message.setdefault(self.session.id_field, f"msg_{uuid.uuid4().hex[:12]}")
        return message

    async def before_tool(self, call: Any) -> tuple:
        """工具执行前。返回 ``(是否放行, 不放行时的替代结果)``。

        产品在这里做安全审核、参数矫正、权限门禁。
        """
        return True, None

    async def execute_tool(self, call: Any) -> Any:
        """实际执行一次工具调用。"""
        executor = getattr(self.runtime, "executor", None)
        if executor is None:
            executor = _CallableToolExecutor(self._fn_map)
        return await executor.execute(call, self.tool_context(call))

    def tool_context(self, call: Any) -> Any:
        """构造交给执行器的上下文。产品可在此补自己的维度。"""
        from flops_agent.tools.registry import ToolContext

        return ToolContext(
            user_id=self.session.owner_id,
            conversation_id=self.session.session_id,
            function_name=call.function.name,
            tool_domains=[],
        )

    async def after_tool(self, call: Any, result: Any) -> Any:
        """结果整形。"""
        return result

    async def build_tool_message(self, call: Any, result: Any) -> Optional[dict]:
        """工具结果 → 写回历史的那条消息。"""
        return {
            "role": "tool",
            "tool_call_id": getattr(call, "id", None),
            "content": _result_to_content(result),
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
    def agent(self):
        """本轮的身份。会话级优先于 runtime 级 —— 一个进程可以有多个人设。"""
        return getattr(self.session, "agent", None) or getattr(self.runtime, "agent", None)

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

    def __repr__(self) -> str:
        return f"<{type(self).__name__} run={self.run.id} step={self.step}>"


__all__ = ["Runner"]
