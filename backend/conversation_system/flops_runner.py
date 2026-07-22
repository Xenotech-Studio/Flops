"""FlopsRunner —— Flops 产品对 ``flops_agent.Runner`` 的实现。

**位置刻意在产品侧**：内核里出现产品专用 Runner，就等于产品知识又住回内核了。

现状（2026-07-22，Run 统一第 8 步进行中）：**生产步循环已由本类驱动** ——
``run_events()``（AgentLoop.run 的移植）在 chat_v2 的 generate_response 里跑，
钩子调用点全部在本类上。产品逻辑仍在两个钩子类（``_FlopsAgentHooks`` 1012 行 +
``_FlopsRunHooks`` 355 行）与闭包工厂（``_build_chatv2_driver`` 840 行）里、经
``ctx.scratch`` 传递 —— 第 8 步的余下工作就是把它们逐条搬成本类方法体。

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

import asyncio
import contextvars
import json
import logging
import time
import uuid
from datetime import datetime
from typing import Any, AsyncIterator, Dict, List, Optional

import app_state

from flops_agent import Interaction, Runner, StepPlan
from flops_agent import events as _ev
from flops_agent.execution import RunStatus
from flops_agent.executor import ToolContext
from flops_agent.hooks import (
    InteractionAction,
    InteractionPlan,
    NoOpHooks,
    StepAction,
    StepPlan as _LegacyStepPlan,
    ToolAction,
    ToolGate,
    TurnDecision,
    _UNSET as _INTERACT_UNSET,
)
from common.terminal_normalize import finalize_exec_terminal_result
from helpers.flowdoc_gate import _flowdoc_coerce_write_to_read_if_gate_blocked
from tools.message_normalize import (
    _extract_text_from_message_content,
    _vision_multimodal_step0_should_omit_tools,
)
from tools.sensitive_review import (
    _get_ask_user_question_key,
    _get_sensitive_review_key,
)
from tools.tool_defs import (
    ASK_USER_QUESTION_TTL_SECONDS,
    ASK_USER_QUESTION_WAIT_SECONDS,
    SENSITIVE_REVIEW_TTL_SECONDS,
    SUSPENDED_USER_INPUT_TTL_SECONDS,
    SUSPEND_RESUME_USER_INPUT,
)
from common.push_apns import push_event as apns_push_event, spawn_push
from .interrupt_helpers import set_pending_user_interaction
from usage_system.metering import (
    build_llm_call_meta,
    extract_context_cache_stats_from_usage,
    parse_usage_from_chunk_or_response,
    stream_extra_kwargs_for_usage,
)
from flops_agent.loop import (
    _STREAM_END,
    _StreamAccumulator,
    _cancelled,
    _hook,
    _result_to_content,
    _tc_to_openai,
)
from llm_system.auxiliary_model import get_litellm_model_and_kwargs
from llm_system.cowriter_layout import (
    apply_coplanner_layout_after_flowtask_tool,
    apply_cowriter_layout_after_flowdoc_tool,
)
from llm_system.dashscope_cache import maybe_apply_dashscope_context_cache
from llm_system.reasoning_wire import wire_assistant_messages_for_model
from llm_system.request_log import write_llm_request_log
from llm_system.thinking_config import (
    default_thinking_strength_for_model,
    thinking_kwargs_smart,
)
from llm_system.vision_caps import get_model_vision_capabilities
from llm_system.wire_prep import (
    balance_tool_calls_for_wire,
    strip_image_url_parts_for_nonvision_model,
)

logger = logging.getLogger(__name__)

# 手动打断时补进历史的 assistant 尾注。**唯一定义点**（server.py 的
# _CHAT_INTERRUPT_MARK 引用本常量）：continue_agent 的剥离逻辑按字面匹配它，
# 两处字面量一旦漂移，打断痕迹就剥不掉。
CHAT_INTERRUPT_MARK = "[用户手动打断回复]"


def pending_tool_calls_key(run_id: str) -> str:
    """Phase-5.C：run 的未收齐工具派发登记（Redis HASH）。原 server._pending_tool_calls_key。"""
    return f"pending_tool_calls:{run_id}"


# Phase-5.C resume 的请求内传递：本步以旧 run_id 接管派发时，执行端路由据此识别
# "这些 tool_call/task 是续跑不是新发"。原 server 同名 contextvars（server 侧旧名重绑）。
_executor_resume_tool_call_ids: contextvars.ContextVar[frozenset] = contextvars.ContextVar(
    "_executor_resume_tool_call_ids", default=frozenset()
)
_executor_resume_task_ids: contextvars.ContextVar[frozenset] = contextvars.ContextVar(
    "_executor_resume_task_ids", default=frozenset()
)


def _format_ask_answers_for_subagent(answers: Any) -> str:
    """把 ask_user_question 的用户选择(answers=[{header,question,answer}])拼成喂回子 agent 的 prompt。

    单题：直接就是选项结果本身（如 "川菜"），不加任何前缀——子 agent 刚问完，自然能对应。
    多题（一个 AskUserQuestion 里问了多个）：逐题列出 "题目：答案"，让子 agent 一一对上。
    """
    items: List[Dict[str, Any]] = []
    if isinstance(answers, list):
        for a in answers:
            if isinstance(a, dict) and str(a.get("answer") or "").strip():
                items.append(a)
    if not items:
        return "用户已做出选择。"
    if len(items) == 1:
        return str(items[0].get("answer") or "").strip()
    lines: List[str] = []
    for a in items:
        v = str(a.get("answer") or "").strip()
        label = str(a.get("header") or a.get("question") or "").strip()
        lines.append(f"{label}：{v}" if label else v)
    return "\n".join(lines)


def _time_offset(start_time: float) -> str:
    """日志前缀用的相对时刻（与 server.get_time_offset 同格式；仅日志，不进帧）。"""
    return f"+{time.time() - start_time:.3f}s"


# 会话存储注入（chatv2_run.set_run_store 同款模式）：staging 的挂起落库要用
# ConversationStore（merge_meta/save）；startup 一次性注入，None 时挂起落库跳过。
_conversation_store: Any = None


def set_conversation_store(store: Any) -> None:
    global _conversation_store
    _conversation_store = store


def _short_tool_label(tool_name: str) -> str:
    """提醒文案里给 tool_name 的简短中文化（未命中即原样返回）。"""
    return {
        "local_exec_command": "本地命令",
        "local_delete": "本地删除",
    }.get(tool_name, tool_name)


def stage_ask_user_question(ctx, tool_index, tool_calls_dict) -> None:
    """ask_user_question 挂起预备（原 _FlopsAgentHooks._stage_ask_user_question）。

    写 ctx.scratch：aq_questions / aq_suspend_tcid / aq_suspend / aq_events；
    写 redis pending 记录 + APNs 提醒；SUSPEND 模式下截断尾部 tool_calls、落 PUI
    标记并保存会话。"""
    result = ctx.scratch.get("current_tool_result")
    if not (isinstance(result, dict) and result.get("status") == "presented"
            and isinstance(result.get("questions"), list) and result.get("questions")):
        return

    aq_questions = result.get("questions")
    aq_key = _get_ask_user_question_key(ctx.user_id, ctx.conversation_id)
    redis_client_user = app_state.redis_client_user

    ctx.scratch["aq_questions"] = aq_questions
    ctx.scratch["aq_suspend_tcid"] = tool_calls_dict[tool_index]['id']
    ctx.scratch["aq_suspend"] = False
    ctx.scratch["aq_events"] = []

    redis_client_user.set(aq_key, json.dumps({
        "status": "pending",
        "questions": aq_questions,
        "tool_index": tool_index,
        "created_at": datetime.now().isoformat(),
    }), ex=(SUSPENDED_USER_INPUT_TTL_SECONDS
            if (SUSPEND_RESUME_USER_INPUT and not ctx.scratch.get("bridge_subagent_ctx"))
            else ASK_USER_QUESTION_TTL_SECONDS))

    ctx.scratch["aq_events"].append(
        _ev.ProductEvent('ask_user_question_required',
            {'type': 'ask_user_question_required', 'tool_name': 'ask_user_question',
             'index': tool_index, 'questions': aq_questions},
            ensure_ascii=False)
    )

    spawn_push(apns_push_event(
        redis_client_user, ctx.user_id,
        kind="need_confirm",
        title="Flops 等你选择",
        body="有一个选择题待你回应",
        conversation_id=ctx.conversation_id,
        extra={"tool_name": "ask_user_question"},
        dedup_ttl=30,
    ))

    # 挂起路径：仅独立提问（非子 agent 桥接）
    if SUSPEND_RESUME_USER_INPUT and not ctx.scratch.get("bridge_subagent_ctx"):
        suspend_tcid = tool_calls_dict[tool_index]['id']
        for _am in reversed(ctx.messages):
            if (isinstance(_am, dict) and _am.get('role') == 'assistant'
                    and isinstance(_am.get('tool_calls'), list)):
                _cut = None
                for _k, _tc in enumerate(_am['tool_calls']):
                    if isinstance(_tc, dict) and str(_tc.get('id') or '') == suspend_tcid:
                        _cut = _k
                        break
                if _cut is not None:
                    _am['tool_calls'] = _am['tool_calls'][: _cut + 1]
                break

        set_pending_user_interaction(ctx.user_id, ctx.conversation_id, {
            "kind": "ask_user_question",
            "tool_call_id": suspend_tcid,
            "tool_name": "ask_user_question",
            "questions": aq_questions,
            "run_id": ctx.scratch.get("chat_run_id", ""),
            "created_at": datetime.now().isoformat(),
            "msg_count_at_suspend": len([_m for _m in ctx.messages if isinstance(_m, dict)]),
        })

        try:
            conversation = ctx.scratch.get("conversation", {})
            _conversation_store.merge_meta(conversation, ctx.user_id, ctx.conversation_id)
            conversation["messages"] = ctx.messages
            conversation["updated_at"] = datetime.now().isoformat()
            _conversation_store.save(ctx.user_id, ctx.conversation_id, conversation)
        except Exception as _susp_e:
            logger.warning(f"[{ctx.request_id}] suspend(ask) save failed: {_susp_e}")

        ctx.scratch["aq_suspend"] = True
        ctx.scratch["aq_events"].append(
            _ev.Suspended({'kind': 'ask_user_question', 'tool_name': 'ask_user_question',
                          'index': tool_index, 'done': True})
        )


def stage_safety_review(ctx, tool_index, tool_calls_dict, tool_name,
                        parsed_tool_args, command_text, cwd_text,
                        matched_rules, local_decision, local_reason, local_advice,
                        executor_ctx, llm_messages) -> None:
    """敏感命令审核 + staging（原 _FlopsAgentHooks._stage_safety_review）。

    写 ctx.scratch：safety_review / safety_review_events / safety_suspend /
    safety_rejected / safety_autoapproved（need_confirm 阻塞等待时另写
    safety_review_id）。"""
    import tools.sensitive_review as _sr

    redis_client_user = app_state.redis_client_user
    ctx.scratch["safety_review"] = None
    ctx.scratch["safety_review_events"] = []
    ctx.scratch["safety_suspend"] = False
    ctx.scratch["safety_rejected"] = False
    ctx.scratch["safety_autoapproved"] = False

    safety_review = _sr.review_sensitive_local_command(
        command_text,
        cwd_text,
        llm_messages,
        matched_rules=matched_rules,
        local_suggested_decision=local_decision,
        local_reason=local_reason,
        local_advice=local_advice,
        user_id=ctx.user_id,
        executor_context=executor_ctx or None,
    )
    ctx.scratch["safety_review"] = safety_review

    ctx.scratch["safety_review_events"].append(
        _ev.ProductEvent('safety_review', {
            'type': 'safety_review',
            'tool_name': tool_name,
            'index': tool_index,
            'review': safety_review,
        })
    )

    review_decision = str(safety_review.get("decision") or "need_confirm_after_warning").strip()

    if review_decision == "need_confirm_after_warning":
        review_id = uuid.uuid4().hex
        review_key = _get_sensitive_review_key(ctx.user_id, ctx.conversation_id, review_id)
        now = datetime.now().isoformat()
        review_payload = {
            "review_id": review_id,
            "status": "pending",
            "decision": review_decision,
            "reason": safety_review.get("reason"),
            "advice": safety_review.get("advice"),
            "command": command_text,
            "cwd": cwd_text,
            "matched_rules": safety_review.get("matched_rules", []),
            "created_at": now,
        }
        redis_client_user.set(review_key, json.dumps(review_payload),
            ex=(SUSPENDED_USER_INPUT_TTL_SECONDS if SUSPEND_RESUME_USER_INPUT else SENSITIVE_REVIEW_TTL_SECONDS))

        confirmation_event = {
            "type": "safety_confirmation_required",
            "tool_name": tool_name,
            "index": tool_index,
            "review_id": review_id,
            "command": command_text,
            "cwd": cwd_text,
            "review": safety_review,
            "requires_confirmation": True,
        }
        result = ctx.scratch.get("current_tool_result")
        if tool_name == "local_delete" and isinstance(result, dict):
            confirmation_event["delete_pending"] = {
                "delete_target": result.get("delete_target"),
                "preflight_stats": result.get("preflight_stats")
                if isinstance(result.get("preflight_stats"), dict) else None,
                "description": result.get("description"),
            }
            confirmation_event["delete_pending"] = {
                k: v for k, v in confirmation_event["delete_pending"].items()
                if v is not None and v != ""
            }
        ctx.scratch["safety_review_events"].append(
            _ev.ProductEvent('confirmation', confirmation_event)
        )

        spawn_push(apns_push_event(
            redis_client_user,
            ctx.user_id,
            kind="need_confirm",
            title="Flops 高风险确认",
            body=f"{_short_tool_label(tool_name)}待你回应",
            conversation_id=ctx.conversation_id,
            extra={"tool_name": tool_name, "review_id": review_id, "decision": review_decision},
            dedup_ttl=30,
        ))

        if SUSPEND_RESUME_USER_INPUT:
            suspend_tcid = tool_calls_dict[tool_index]['id']
            for _am in reversed(ctx.messages):
                if isinstance(_am, dict) and _am.get('role') == 'assistant' and isinstance(_am.get('tool_calls'), list):
                    _cut = None
                    for _k, _tc in enumerate(_am['tool_calls']):
                        if isinstance(_tc, dict) and str(_tc.get('id') or '') == suspend_tcid:
                            _cut = _k
                            break
                    if _cut is not None:
                        _am['tool_calls'] = _am['tool_calls'][: _cut + 1]
                    break

            set_pending_user_interaction(ctx.user_id, ctx.conversation_id, {
                "kind": "sensitive_review",
                "review_id": review_id,
                "tool_call_id": suspend_tcid,
                "tool_name": tool_name,
                "parsed_tool_args": parsed_tool_args,
                "safety_review": safety_review,
                "run_id": ctx.scratch.get("chat_run_id", ""),
                "created_at": now,
                "msg_count_at_suspend": len([_m for _m in ctx.messages if isinstance(_m, dict)]),
            })
            try:
                conversation = ctx.scratch.get("conversation", {})
                _conversation_store.merge_meta(conversation, ctx.user_id, ctx.conversation_id)
                conversation["messages"] = ctx.messages
                conversation["updated_at"] = datetime.now().isoformat()
                _conversation_store.save(ctx.user_id, ctx.conversation_id, conversation)
            except Exception as _susp_e:
                logger.warning(f"[{ctx.request_id}] suspend(sensitive) save failed: {_susp_e}")

            ctx.scratch["safety_suspend"] = True
            ctx.scratch["safety_review_events"].append(
                _ev.Suspended({'kind': 'sensitive_review', 'review_id': review_id,
                              'tool_name': tool_name, 'index': tool_index, 'done': True})
            )
            return

        # 阻塞等待模式：循环轮询用户决定
        ctx.scratch["safety_review_id"] = review_id
        return

    if review_decision == "dangerous_without_confirm":
        ctx.scratch["safety_rejected"] = True
    else:
        ctx.scratch["safety_autoapproved"] = True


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
    """Flops 的一轮对话执行。**生产 chat_v2 步循环即本类 ``run_events()``。**

    迁移纪律：钩子方法体一条条搬进本类，每搬一条跑一次 golden —— 跳过委托期直接
    重写的话，帧序一旦对不上就无从判断是搬错了哪条。上面的 kernel 契约覆写点
    （plan_step / build_request / …）是 emit 形态的落点，等钩子体搬完、run_events
    翻 emit 时启用。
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

    # ── 已迁入的钩子体（Run 统一第 8 步：逐条从 _FlopsRunHooks 搬来）────────
    #
    # 命名 `_h_<hook>` = 过渡期 pull 形态的产品步骤；体内 `self.hooks.X(...)` 是
    # 原 `super().X(...)`（该方法已从 _FlopsRunHooks 删除，属性解析恰好落到基类
    # _FlopsAgentHooks 的同一实现——帧发射层还没搬，搬完后这些调用再逐条内联）。

    async def _h_before_step(self, ctx):
        """step top：产品步态刷新 → 挂起重入 → 帧发射层桥接/Phase-5.C resume。"""
        s = ctx.scratch
        prep = s.get("prepare_step")
        if prep is not None:
            prep(ctx.step)
        # 挂起/恢复重入（内联 15411 同源）：必须在 Phase-5.C 检测之前——
        # 挂起轮尾部那条 assistant.tool_calls + 残留 pending_tool_calls 会被
        # Phase-5.C 误判成"派发未收齐"，从而重发 ask_user_question 再问一遍。
        if ctx.step == 0:
            resume_ui = s.get("apply_resume_user_interaction")
            if resume_ui is not None:
                _rio = await resume_ui()
                if _rio is not None:
                    if getattr(_rio, "sse_event", None):
                        await ctx.emit(f"data: {_rio.sse_event}\n\n")
                    if getattr(_rio, "should_return", False):
                        return _LegacyStepPlan.stop("resume_user_interaction")
        return await self._plan_step_bridges(ctx)

    @staticmethod
    def _recent_assistant_has_reasoning(messages) -> bool:
        """近 12 条里有带 reasoning 的 assistant 轮（合成轮据此补一段思考，与历史一致）。"""
        return any(
            isinstance(_m, dict)
            and _m.get("role") == "assistant"
            and (_m.get("reasoning_content") or "").strip()
            for _m in messages[-12:]
        )

    async def _plan_step_bridges(self, ctx) -> _LegacyStepPlan:
        """步顶桥接注入 → SKIP_LLM，否则 PROCEED（原基类 before_step 体）。

        1. Phase-5.C resume —— step 0 且尾条 assistant.tool_calls 悬空 + Redis
           pending_tool_calls 存在 → 直接派发既有调用（设 resume contextvars），跳过 LLM。
        2. ask_user_question 桥接 —— staged 的子 agent 提问 → 注入合成 ask_user_question。
        3. subagent_continue 桥接 —— staged 的用户答案 → 注入合成 subagent_continue。
        """
        s = ctx.scratch
        step = ctx.step
        request_id = ctx.request_id
        request_start_time = s.get("request_start_time", 0.0)
        is_chat_v2 = s.get("is_chat_v2", False)
        chat_run_id = s.get("chat_run_id", "")
        messages = ctx.messages
        llm_messages = ctx.llm_messages
        s["resume_dispatch_only_this_step"] = False
        redis_client = app_state.redis_client_user

        # 1) Phase-5.C resume
        if step == 0 and is_chat_v2 and chat_run_id and redis_client and messages:
            _last_msg = messages[-1] if isinstance(messages[-1], dict) else None
            if (
                _last_msg
                and _last_msg.get('role') == 'assistant'
                and isinstance(_last_msg.get('tool_calls'), list)
                and _last_msg['tool_calls']
            ):
                try:
                    pending_key = pending_tool_calls_key(chat_run_id)
                    if redis_client.exists(pending_key):
                        tool_calls_dict = list(_last_msg['tool_calls'])
                        s["assistant_msg"] = dict(_last_msg)
                        s["tool_message_content"] = _last_msg.get('content') or ''
                        _resume_tool_call_ids = {
                            str((tc.get('id') if isinstance(tc, dict) else None) or '')
                            for tc in tool_calls_dict
                        }
                        _resume_tool_call_ids.discard('')
                        _resume_task_ids = set()
                        try:
                            _hash_raw = redis_client.hgetall(pending_key) or {}
                            for _k_b, _v_b in _hash_raw.items():
                                _v_s = _v_b.decode("utf-8") if isinstance(_v_b, bytes) else str(_v_b)
                                try:
                                    _entry = json.loads(_v_s)
                                except Exception:
                                    continue
                                if isinstance(_entry, dict):
                                    _tid = str(_entry.get("task_id") or "").strip()
                                    if _tid:
                                        _resume_task_ids.add(_tid)
                        except Exception:
                            pass
                        _executor_resume_tool_call_ids.set(frozenset(_resume_tool_call_ids))
                        _executor_resume_task_ids.set(frozenset(_resume_task_ids))
                        s["resume_dispatch_only_this_step"] = True
                        logger.info(
                            f"[{request_id}] {_time_offset(request_start_time)} "
                            f"Phase 5.C resume: skip LLM, dispatch existing {len(tool_calls_dict)} tool_call(s); "
                            f"resumed task_ids={len(_resume_task_ids)}"
                        )
                        return _LegacyStepPlan.skip_llm(tool_calls_dict)
                except Exception as _resume_e:
                    logger.warning(f"resume detection failed: {_resume_e}")

        # 2) ask_user_question bridge
        auto_ask = s.get("auto_ask_pending_questions")
        if auto_ask:
            s["auto_ask_pending_questions"] = None
            _bridge_id = f"call_{uuid.uuid4().hex[:12]}_flops_auto_ask"
            _bridge_tc = {
                "id": _bridge_id,
                "type": "function",
                "function": {
                    "name": "ask_user_question",
                    "arguments": json.dumps({"questions": auto_ask}, ensure_ascii=False),
                },
            }
            _bridge_asst = {"role": "assistant", "content": "", "tool_calls": [_bridge_tc]}
            if self._recent_assistant_has_reasoning(messages):
                _bridge_asst["reasoning_content"] = (
                    "子 agent 需要用户在几个选项里拍板。我直接把这个问题原样转呈给用户选择，不替他猜。"
                )
            messages.append(_bridge_asst)
            llm_messages.append(_bridge_asst)
            s["assistant_msg"] = _bridge_asst
            s["tool_message_content"] = ""
            s["resume_dispatch_only_this_step"] = True
            logger.info(
                f"[{request_id}] {_time_offset(request_start_time)} "
                f"自动桥接 pending_question → 注入 ask_user_question（无叙述），跳过 LLM 直接 dispatch"
            )
            return _LegacyStepPlan.skip_llm([_bridge_tc])

        # 3) subagent_continue bridge
        auto_cont = s.get("auto_continue_subagent")
        if auto_cont:
            s["auto_continue_subagent"] = None
            _cont_prompt = _format_ask_answers_for_subagent(auto_cont.get("answers"))
            _cont_args = {
                "agent_type": auto_cont.get("agent_type") or "claude",
                "session_id": auto_cont.get("session_id") or "",
                "prompt": _cont_prompt,
            }
            _cont_id = f"call_{uuid.uuid4().hex[:12]}_flops_auto_continue"
            _cont_tc = {
                "id": _cont_id,
                "type": "function",
                "function": {
                    "name": "subagent_continue",
                    "arguments": json.dumps(_cont_args, ensure_ascii=False),
                },
            }
            _cont_asst = {"role": "assistant", "content": "", "tool_calls": [_cont_tc]}
            if self._recent_assistant_has_reasoning(messages):
                _cont_asst["reasoning_content"] = (
                    "用户已做出选择。我把结果原样喂回子 agent 让它继续，不另外发挥。"
                )
            messages.append(_cont_asst)
            llm_messages.append(_cont_asst)
            s["assistant_msg"] = _cont_asst
            s["tool_message_content"] = ""
            s["resume_dispatch_only_this_step"] = True
            logger.info(
                f"[{request_id}] {_time_offset(request_start_time)} "
                f"自动续接 subagent（无叙述）→ 注入 subagent_continue 把用户选择喂回 session "
                f"{str(_cont_args['session_id'])[:8]}，跳过 LLM 直接 dispatch"
            )
            return _LegacyStepPlan.skip_llm([_cont_tc])

        return _LegacyStepPlan.proceed()

    async def _h_build_request(self, ctx):
        """LLM 请求：先发"思考中"帧（inline 14486），补 llm_call_start 打点。"""
        s = ctx.scratch
        if not s.get("resume_dispatch_only_this_step"):
            await ctx.emit(_ev.ReasoningDelta(phase="start"))
        mark = s.get("mark_timing")
        if mark is not None and not s.get("_timing_step_emitted"):
            mark("llm_call_start")
        req = await self._build_completion_kw(ctx)
        # 请求即将发出：本步计时基线 + TTFT 起点。
        s["_step_started_at"] = time.time()
        if mark is not None and not s.get("_ts_await_marked"):
            s["_ts_await_marked"] = True
            mark("llm_call_await_start")
        return req


    async def _build_completion_kw(self, ctx):
        """本步 LLM completion kwargs（原基类 build_request 体）：dashscope 显式
        cache → wire 整形 → 非视觉剥图 → tool_calls 补齐归位 → 视觉首轮省 tools
        判定 → 请求落盘 → litellm model/kwargs + smart thinking → 组装。
        输入取 scratch；旁路输出（call_messages / omit_tools_for_vision /
        request_params）写回 scratch。"""
        s = ctx.scratch
        model_for_user = s["model_for_user"]
        available_tools = s.get("available_tools") or []
        step = ctx.step
        request_id = ctx.request_id
        conversation_id = ctx.conversation_id
        user_id = ctx.user_id
        request_start_time = s.get("request_start_time", 0.0)

        msgs_before_context_cache = s["msgs_before_context_cache"]
        _cm_after_dash = maybe_apply_dashscope_context_cache(
            msgs_before_context_cache, model_for_user
        )
        dashscope_explicit_cache_attempted = _cm_after_dash is not msgs_before_context_cache
        call_messages = wire_assistant_messages_for_model(model_for_user, _cm_after_dash)
        call_messages = strip_image_url_parts_for_nonvision_model(call_messages, model_for_user)
        call_messages = balance_tool_calls_for_wire(call_messages)

        _omit_tools_for_vision = _vision_multimodal_step0_should_omit_tools(step, call_messages)
        _tools_for_request = [] if _omit_tools_for_vision else available_tools
        if _omit_tools_for_vision:
            logger.info(
                f"[{request_id}] {_time_offset(request_start_time)} "
                "多模态首轮本步不传 tools（避免部分供应商丢图）；"
                "若需强制带工具请设 FLOPS_CHAT_VISION_WITH_TOOLS=1"
            )

        write_llm_request_log(
            tag=f"chat_{request_id}_step{step + 1}_stream",
            payload={
                "kind": "chat_stream",
                "request_id": request_id,
                "conversation_id": conversation_id,
                "user_id": user_id,
                "step": step + 1,
                "model": model_for_user,
                "messages": call_messages,
                "tools": _tools_for_request,
                "vision_step_omits_tools": _omit_tools_for_vision,
                "stream": True,
                "context_cache": {
                    "dashscope_explicit_attempted": dashscope_explicit_cache_attempted,
                    "note": "若为 true，表示已在 messages 中注入百炼显式 cache_control；"
                    "是否命中见同一步的 *_stream_usage 日志中的 cached_tokens。",
                },
            },
        )
        _lm_model, _lm_kw = get_litellm_model_and_kwargs(model_for_user)
        _stream_kw = dict(_lm_kw)
        _stream_kw.update(stream_extra_kwargs_for_usage(model_for_user))
        _measured_caps = get_model_vision_capabilities(model_for_user)
        _thinking_kw = thinking_kwargs_smart(
            model_for_user,
            user_strength=s.get("thinking_strength_request"),
            measured=_measured_caps,
        )
        _thk_label = (
            s.get("thinking_strength_request")
            or (default_thinking_strength_for_model(model_for_user, measured=_measured_caps) or "off")
        )
        logger.info(
            f"[{request_id}] {_time_offset(request_start_time)} "
            f"请求 LLM acompletion stream=True（tools={'omit' if _omit_tools_for_vision else len(available_tools)}，"
            f"thinking={_thk_label}）"
        )
        _completion_kw: Dict[str, Any] = {
            "model": _lm_model,
            "messages": call_messages,
            "stream": True,
            **_stream_kw,
            **_thinking_kw,
        }
        if not _omit_tools_for_vision:
            _completion_kw["tools"] = available_tools

        _mark_timing = s.get("mark_timing")
        if _mark_timing is not None and not s.get("timing_kw_built_marked"):
            s["timing_kw_built_marked"] = True
            _mark_timing("completion_kw_built")
        # step_timings frame (once per step) when the loop has staged the dict
        if s.get("step_timings") is not None and not s.get("_timing_step_emitted"):
            s["_timing_step_emitted"] = True
            await ctx.emit(_ev.ProductEvent('step_timings', {
                'type': 'step_timings', 'conversation_id': ctx.conversation_id,
                'run_id': s.get("chat_run_id", ""), 'timings': dict(s["step_timings"]),
            }))

        _request_params = {
            "model": _lm_model,
            "stream": True,
            "temperature": _completion_kw.get("temperature"),
            "max_tokens": _completion_kw.get("max_tokens"),
            "api_base": _completion_kw.get("api_base"),
            "extra_headers": bool(_completion_kw.get("extra_headers")),
            "thinking": _thinking_kw,
            "tools_count": len(available_tools) if available_tools else 0,
        }
        s["call_messages"] = call_messages
        s["omit_tools_for_vision"] = _omit_tools_for_vision
        s["request_params"] = _request_params
        return _completion_kw

    async def _h_on_stream_end(self, ctx) -> None:
        """流结束：本步 usage 记账 + assistant 消息的 metadata.llm。"""
        s = ctx.scratch
        if s.get("reasoning_started_ts") is not None and s.get("reasoning_ended_ts") is None:
            s["reasoning_ended_ts"] = time.monotonic()
        usage = s.get("_last_step_usage")
        model = s.get("model_for_user") or ""
        tracker = s.get("usage_session")
        if tracker is not None:
            tracker.add_step(model, usage)
        mark = s.get("mark_timing")
        timings = s.get("step_timings") or {}
        if not s.get("_ts_step_end_marked") and (
            "first_text_chunk" in timings or "first_stream_chunk" in timings
        ):
            s["_ts_step_end_marked"] = True
            if mark:
                mark("step_end")
        s["last_call_meta"] = build_llm_call_meta(
            model=model,
            usage=usage,
            cache_stats=extract_context_cache_stats_from_usage(s.get("_last_stream_usage_raw")),
            finish_reason=s.get("_stream_finish_reason"),
            step=ctx.step + 1,
            duration_s=time.time() - (s.get("_step_started_at") or time.time()),
            request_params=s.get("request_params"),
            time_to_first_token_ms=(s.get("compute_ttft_ms") or (lambda: 0))(),
            thinking_time_ms=(s.get("compute_thinking_ms") or (lambda: None))(),
            text_generation_ms=(s.get("compute_text_generation_ms") or (lambda: 0))(),
        )

    async def _h_after_tool(self, call, result, ctx):
        """结果整形（终端折叠归一 + agent_blocks 兜底 + pending_question staging）
        + subagent duration_seconds + ask 桥接续接。"""
        s = ctx.scratch
        tool_name = call.function.name
        # ── 原基类 after_tool 体：终端结果归一 + 子 agent 提问桥接 staging ──
        acc_partial = s.get("acc_partial")
        if isinstance(result, dict) and tool_name in (
            "local_exec_command",
            "local_cursor_agent",
            "local_claude_agent",
            "subagent_start",
            "subagent_continue",
        ):
            _raw_stream_stdout = acc_partial.get("stdout") if isinstance(acc_partial, dict) else None
            result = finalize_exec_terminal_result(
                result, raw_stream_stdout=_raw_stream_stdout
            )
            if (
                tool_name in ("subagent_start", "subagent_continue")
                and isinstance(result, dict)
                and not result.get("agent_blocks")
                and isinstance(acc_partial, dict)
            ):
                _ab = acc_partial.get("agent_blocks")
                if isinstance(_ab, list) and _ab:
                    result["agent_blocks"] = _ab

            # pending_question staging：子 agent 的 AskUserQuestion 是被我们主动打断的
            # "提问"，不是失败。抹平该工具块的失败态（不显示红「失败」），然后 staging
            # 下一步自动桥接（auto_ask / auto_continue）。
            if (
                tool_name in ("subagent_start", "subagent_continue")
                and isinstance(result, dict)
                and result.get("pending_question")
                and isinstance(result.get("agent_blocks"), list)
            ):
                for _b in result["agent_blocks"]:
                    if (
                        isinstance(_b, dict)
                        and _b.get("type") == "tool"
                        and str(_b.get("tool_name") or "") == "AskUserQuestion"
                    ):
                        _b["result"] = {"stdout": "", "success": True}
                        _b["status"] = "completed"
                # 触发下一步自动桥接：不经 LLM 直接替 agent 注入 ask_user_question
                _pq_obj = result.get("pending_question")
                _pq_qs = _pq_obj.get("questions") if isinstance(_pq_obj, dict) else None
                _pq_sid = str(result.get("session_id") or "").strip()
                if isinstance(_pq_qs, list) and _pq_qs and _pq_sid:
                    s["auto_ask_pending_questions"] = _pq_qs
                    # 记住是哪个子 agent 会话在等答案，供答完后自动 subagent_continue 回传
                    s["bridge_subagent_ctx"] = {
                        "agent_type": str(
                            (s.get("parsed_tool_args") or {}).get("agent_type")
                            or result.get("agent_type")
                            or "claude"
                        ).strip()
                        or "claude",
                        "session_id": _pq_sid,
                    }
        t0 = s.get("_tool_started_at")
        if (
            t0
            and tool_name in (
                "subagent_start", "subagent_continue", "local_claude_agent", "local_cursor_agent",
            )
            and isinstance(result, dict)
        ):
            result.setdefault("duration_seconds", round(time.time() - t0, 1))
        # 桥接收尾（内联 15986 同源）：替子 agent 转呈的提问答完 → 下一步自动 subagent_continue
        if tool_name == "ask_user_question" and s.get("bridge_subagent_ctx"):
            if isinstance(result, dict) and result.get("status") == "answered":
                s["auto_continue_subagent"] = {
                    **s["bridge_subagent_ctx"],
                    "answers": result.get("answers"),
                }
            s["bridge_subagent_ctx"] = None
        return result

    async def _h_on_loop_start(self, ctx) -> None:
        """入场帧：context_projection_l1（循环侧 staged 时）。"""
        _proj_l1 = ctx.scratch.get("context_projection_l1")
        if _proj_l1 is not None:
            await ctx.emit(_ev.ProductEvent('context_projection_l1', {
                'type': 'context_projection_l1', 'conversation_id': ctx.conversation_id,
                'context_projection_l1': _proj_l1,
            }, ensure_ascii=False))

    async def _h_on_event(self, event, ctx):
        """流事件透传，在首个实质 chunk / 首个正文处发流式计时帧。"""
        s = ctx.scratch
        tname = type(event).__name__
        if tname in ("TextDelta", "ReasoningDelta", "ToolCallStarted", "ToolCallArgsDelta"):
            if not s.get("_timing_stream_emitted") and s.get("timings_stream") is not None:
                s["_timing_stream_emitted"] = True
                await ctx.emit(_ev.ProductEvent('step_timings_stream', {
                    'type': 'step_timings_stream', 'conversation_id': ctx.conversation_id,
                    'run_id': s.get("chat_run_id", ""), 'timings': s["timings_stream"],
                }))
        if tname == "TextDelta" and not s.get("_timing_final_emitted") and s.get("timings_final") is not None:
            s["_timing_final_emitted"] = True
            await ctx.emit(_ev.ProductEvent('step_timings_final', {
                'type': 'step_timings_final', 'conversation_id': ctx.conversation_id,
                'run_id': s.get("chat_run_id", ""), 'timings': s["timings_final"],
            }))
        return event

    async def _h_on_tool_executing(self, call, idx, ctx) -> None:
        """产品 tool_start 帧 + 流打开 ToolResultDelta（紧随 ToolExecuting 之后）。"""
        tool_name = call.function.name
        tool_args_text = ctx.scratch.get("tool_args_text")
        if tool_args_text is None:
            _ta = getattr(call.function, "arguments", "")
            tool_args_text = _ta if isinstance(_ta, str) else json.dumps(_ta, ensure_ascii=False)
        await ctx.emit(_ev.ProductEvent('tool_start', {
            'type': 'tool_start', 'tool_name': tool_name,
            'arguments': tool_args_text, 'index': idx,
        }))
        await ctx.emit(_ev.ToolResultDelta(idx, {'set': {}}))

    async def _h_on_chunk(self, chunk, ctx) -> None:
        """原始 chunk：计时打点 / usage 捕获 / 正文累积 / TTS 喂流。"""
        s = ctx.scratch
        mark = s.get("mark_timing")
        timings = s.get("step_timings") or {}
        timing_on = bool(s.get("timing_enabled"))

        delta = chunk.choices[0].delta if (getattr(chunk, "choices", None)) else None
        has_think = bool(delta is not None and (
            getattr(delta, "reasoning_content", None) or getattr(delta, "thinking", None)
            or getattr(delta, "reasoning", None)))
        has_text = bool(delta is not None and getattr(delta, "content", None))
        has_tool = bool(delta is not None and getattr(delta, "tool_calls", None))

        # 首 token 打点 + timings_stream staging
        if not s.get("_ts_first_chunk_marked") and (has_think or has_text):
            s["_ts_first_chunk_marked"] = True
            if mark:
                mark("first_stream_chunk")
                if has_think:
                    mark("first_thinking_chunk")
                if has_text:
                    mark("first_text_chunk")
            if timing_on:
                s["timings_stream"] = {
                    k: timings[k]
                    for k in ("completion_kw_built", "llm_call_start", "llm_call_await_start",
                              "first_stream_chunk", "first_thinking_chunk", "first_text_chunk")
                    if k in timings
                }
        # 真实 TTFT：跳过 role-only 空开场帧
        if delta is not None and not s.get("_ts_substantive_marked") and (has_think or has_text or has_tool):
            s["_ts_substantive_marked"] = True
            if mark:
                mark("first_substantive_chunk")

        # usage / finish_reason —— 只存在于原始 chunk，进不了事件流，故需本 seam
        raw_usage = getattr(chunk, "usage", None)
        if raw_usage is None and isinstance(chunk, dict):
            raw_usage = chunk.get("usage")
        if raw_usage is not None:
            s["_last_stream_usage_raw"] = raw_usage
        parsed_usage = parse_usage_from_chunk_or_response(chunk)
        if parsed_usage:
            s["_last_step_usage"] = parsed_usage
        if getattr(chunk, "choices", None):
            fr = getattr(chunk.choices[0], "finish_reason", None)
            if fr:
                s["_stream_finish_reason"] = fr

        if has_text:
            txt = delta.content
            logger.info(
                f"[{ctx.request_id}] [TEXT流式] "
                f"{(txt or '').replace(chr(13), chr(92) + 'r').replace(chr(10), chr(92) + 'n')}"
            )
            s["assistant_message"] = (s.get("assistant_message") or "") + txt
            if s.get("reasoning_started_ts") is not None and s.get("reasoning_ended_ts") is None:
                s["reasoning_ended_ts"] = time.monotonic()
            if not s.get("_timing_final_staged"):
                s["_timing_final_staged"] = True
                if mark:
                    mark("first_text_ms")
                if timing_on and "first_text_ms" in timings:
                    ft = {
                        k: timings[k]
                        for k in ("completion_kw_built", "llm_call_start", "llm_call_await_start",
                                  "first_stream_chunk", "first_substantive_chunk", "first_thinking_ms")
                        if k in timings
                    }
                    ft["first_text_ms"] = timings["first_text_ms"]
                    s["timings_final"] = ft
            tts = s.get("tts_synth")
            if tts is not None:
                try:
                    tts.feed(txt)
                except Exception:
                    pass

        if delta is not None:
            for attr in ("reasoning_content", "thinking", "reasoning"):
                rchunk = getattr(delta, attr, None)
                if isinstance(rchunk, str) and rchunk:
                    if s.get("reasoning_started_ts") is None:
                        s["reasoning_started_ts"] = time.monotonic()
                    if not s.get("_ts_first_thinking_ms_marked"):
                        s["_ts_first_thinking_ms_marked"] = True
                        if mark:
                            mark("first_thinking_ms")
                    s["reasoning_message_content"] = (s.get("reasoning_message_content") or "") + rchunk
                    break

        # tool_calls 分片累积：供取消快照复原"打断时已生成到哪"
        if has_tool:
            acc = s.setdefault("_accumulated_tool_calls", [])
            for tc in delta.tool_calls:
                i = getattr(tc, "index", len(acc))
                while len(acc) <= i:
                    acc.append({"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                if getattr(tc, "id", None):
                    acc[i]["id"] = tc.id
                fn = getattr(tc, "function", None)
                if fn is not None:
                    if getattr(fn, "name", None):
                        acc[i]["function"]["name"] += fn.name
                    if getattr(fn, "arguments", None):
                        acc[i]["function"]["arguments"] += fn.arguments

    async def _h_before_tool(self, call, ctx):
        """per-slot staging（args 解析/malformed 判定）→ FlowDoc 门禁 / malformed 拒执行；
        DENY 槽补帧。"""
        s = ctx.scratch
        stage = s.get("stage_tool_slot")
        i = int(s.get("_dispatch_slot", 0))
        if stage is not None:
            stage(i)
        gate = await self._gate_tool(call, ctx)
        if gate.action is ToolAction.DENY:
            # 内联 15542-15586 帧序：DENY 槽同样走 ready(改写后)/executing/tool_start/
            # 流开启 set{}，内核 DENY 短路不发这些帧 → 在此补齐
            tcd = s.get("tool_calls_dict") or []
            _td = tcd[i] if i < len(tcd) else {"function": {}}
            _name = (_td.get("function") or {}).get("name") or ""
            _args = (_td.get("function") or {}).get("arguments")
            _args_text = _args if isinstance(_args, str) else json.dumps(_args, ensure_ascii=False)
            await ctx.emit(_ev.ToolCallReady(i, _name, _args_text))
            await ctx.emit(_ev.ToolExecuting(i))
            await ctx.emit(_ev.ProductEvent('tool_start', {
                'type': 'tool_start', 'tool_name': _name,
                'arguments': _args_text, 'index': i,
            }))
            await ctx.emit(_ev.ToolResultDelta(i, {'set': {}}))
        return gate

    async def _gate_tool(self, call, ctx) -> ToolGate:
        """执行前门禁（原基类 before_tool 体）：两类 args-only skip 走既有跳执行通道。
        - FlowDoc 写→读矫正（就地改 tool_calls_dict[i]，代执行出预构造 doc_read 结果）
        - 参数非法/截断 → 罐头错误结果让模型改正（防 partial-stream 卡死）
        ``ctx.scratch['skip_kind']`` 告诉循环走哪条日志/展示路径。"""
        s = ctx.scratch
        tool_name = s["tool_name"]
        i = s["slot_index"]
        tool_calls_dict = s["tool_calls_dict"]

        _coerced, _coerced_res = await _flowdoc_coerce_write_to_read_if_gate_blocked(
            tool_name=tool_name,
            parsed_tool_args=s["parsed_tool_args"],
            user_id=ctx.user_id,
            conversation_id=ctx.conversation_id,
            flops_authorization=s["flops_authorization"],
            tool_calls_dict=tool_calls_dict,
            assistant_msg=s["assistant_msg"],
            slot_index=i,
        )
        if _coerced and _coerced_res is not None:
            s["skip_kind"] = "flowdoc"
            return ToolGate.deny(_coerced_res)

        if s["tool_args_malformed"]:
            fail_kind = s["tool_args_fail_kind"]
            parse_err = s["tool_args_parse_err"]
            tool_args_text = s["tool_args_text"]
            if fail_kind == "invalid_json":
                _malformed_err = (
                    "工具调用参数不是合法 JSON："
                    f"模型生成了非法 JSON（{parse_err or '语法错误'}），"
                    "已跳过本次工具执行；请修正格式后重新发起该工具调用"
                    "（注意所有字符串值都要用双引号包裹）。"
                    f"（原始参数片段：{tool_args_text[:200]}）"
                )
            elif fail_kind == "not_object":
                _malformed_err = (
                    "工具调用参数是合法 JSON 但不是对象（应为 {...} 形式），"
                    "已跳过本次工具执行；请重新发起该工具调用。"
                    f"（原始参数片段：{tool_args_text[:200]}）"
                )
            else:
                _malformed_err = (
                    "工具调用参数不是合法 JSON 对象，疑似流式响应被中断 / 截断，已跳过本次工具执行；"
                    "请重新发起该工具调用。"
                    f"（原始参数片段：{tool_args_text[:200]}）"
                )
            s["skip_kind"] = "malformed"
            return ToolGate.deny({
                "success": False,
                "error": _malformed_err,
                "tool_args_malformed": True,
                "tool_args_fail_kind": fail_kind or "truncated",
            })

        s["skip_kind"] = None
        return ToolGate.proceed()

    async def _block_wait(self, ctx, kind):
        """通用阻塞等待异步生成器：轮询已解出的结果，间歇发保活帧。
        产品经 scratch 提供 ``<kind>_poll``（async () -> result|None）及可选
        ``<kind>_keepalive`` / ``_poll_interval`` / ``_keepalive_every`` /
        ``_timeout`` / ``_timeout_result``。"""
        s = ctx.scratch
        poll = s.get(f"{kind}_poll")
        keepalive = s.get(f"{kind}_keepalive", ": ask-keepalive\n\n")
        interval = s.get(f"{kind}_poll_interval", 1.0)
        keepalive_every = s.get(f"{kind}_keepalive_every", 15.0)
        timeout = s.get(f"{kind}_timeout", float(ASK_USER_QUESTION_WAIT_SECONDS))
        timeout_result = s.get(f"{kind}_timeout_result", {"success": False, "status": "timeout"})
        waited = 0.0
        since_keepalive = 0.0
        while waited < timeout:
            res = (await poll()) if poll is not None else None
            if res is not None:
                yield None, res
                return
            if since_keepalive >= keepalive_every:
                since_keepalive = 0.0
                yield keepalive, _INTERACT_UNSET
            await asyncio.sleep(interval)
            waited += interval
            since_keepalive += interval
        yield None, timeout_result

    async def _h_after_execute(self, call, result, idx, ctx):
        """ask_user_question 完整 staging（PUI/redis/截断/落库）→ 挂起或 block-wait；
        敏感命令二次确认同款。staging 闭包与 _stage_ask_user_question/_block_wait
        仍住在帧发射层（self.hooks），随基类搬迁一起迁入。"""
        s = ctx.scratch
        tool_name = call.function.name
        if (
            tool_name == "ask_user_question" and isinstance(result, dict)
            and result.get("status") == "presented"
            and isinstance(result.get("questions"), list)
        ):
            # 与内联 16723 同源：写 aq redis 记录 + PUI 标记 + 尾截断 + 落库 + APNs，
            # 事件（ask_user_question_required / Suspended）staged 进 aq_events。
            s["current_tool_result"] = result
            stage_ask_user_question(ctx, idx, s.get("tool_calls_dict") or [])
            _suspend_marker = None
            for _e in s.get("aq_events") or []:
                if isinstance(_e, _ev.Suspended):
                    _suspend_marker = _e.marker
                    continue
                await ctx.emit(_e)
            if s.get("aq_suspend"):
                return InteractionPlan.suspend(_suspend_marker or {
                    'kind': 'ask_user_question', 'tool_name': 'ask_user_question',
                    'index': idx, 'done': True,
                })
            return InteractionPlan.wait(self._block_wait(ctx, "ask"))
        # 敏感命令二次确认：产品 staging（tmp 预放行 / 审核 / 挂起 / 退回重想 / 阻塞等待）。
        # 不走帧发射层默认：那边会把 staged 的 Suspended 先 emit 一次、循环又发一次。
        if isinstance(result, dict) and result.get("requires_double_check"):
            prep = s.get("safety_prepare")
            if prep is not None:
                handled, result = await prep(call, result, idx)
                if not handled:
                    return InteractionPlan.cont(result)
                _suspend_marker = None
                for _e in s.get("safety_review_events") or []:
                    if isinstance(_e, _ev.Suspended):
                        _suspend_marker = _e.marker
                        continue
                    await ctx.emit(_e)
                if s.get("safety_suspend"):
                    return InteractionPlan.suspend(_suspend_marker or {
                        'kind': 'sensitive_review', 'tool_name': call.function.name,
                        'index': idx, 'done': True,
                    })
                if s.get("safety_rejected"):
                    return InteractionPlan.cont(s.get("safety_result", result))
                if s.get("safety_poll") is not None:
                    return InteractionPlan.wait(self._block_wait(ctx, "safety"))
                return InteractionPlan.cont(s.get("safety_result", result))
        # ── 原基类 after_execute 兜底尾巴（上面两分支未命中时）────────────────
        # ask/sensitive 的主路径已在本方法上段拦截；下面两个分支只有在 staging 闭包
        # 缺席（safety_prepare is None）等边角才可达，随基类体一并迁入保持语义原样。
        if (tool_name == "ask_user_question" and isinstance(result, dict)
                and result.get("status") == "presented"
                and isinstance(result.get("questions"), list)):
            await ctx.emit(_ev.ProductEvent('ask_user_question_required', {
                'type': 'ask_user_question_required', 'tool_name': 'ask_user_question',
                'index': idx, 'questions': result.get("questions"),
            }, ensure_ascii=False))
            if SUSPEND_RESUME_USER_INPUT and not s.get("bridge_subagent_ctx"):
                return InteractionPlan.suspend({
                    'kind': 'ask_user_question', 'tool_name': 'ask_user_question',
                    'index': idx, 'done': True,
                })
            return InteractionPlan.wait(self._block_wait(ctx, "ask"))
        if isinstance(result, dict) and result.get("requires_double_check"):
            stage = s.get("safety_stage")   # loop 侧注入的 () -> None（跑 _stage_safety_review）
            if callable(stage):
                stage()
            for _e in s.get("safety_review_events", []):
                await ctx.emit(_e)
            if s.get("safety_suspend"):
                return InteractionPlan.suspend(s.get("safety_suspend_marker") or {
                    'kind': 'sensitive_review', 'tool_name': tool_name, 'index': idx, 'done': True,
                })
            if s.get("safety_rejected"):
                return InteractionPlan.cont(s.get("safety_result", result))
            if s.get("safety_poll") is not None:
                return InteractionPlan.wait(self._block_wait(ctx, "safety"))
            return InteractionPlan.cont(s.get("safety_result", result))
        return InteractionPlan.cont()

    async def _h_prepare_dispatch(self, tool_calls, ctx):
        """dispatch 改写：静默开包/invoke_skill 前后插 + pre-dispatch save。"""
        stage = ctx.scratch.get("stage_dispatch")
        if stage is None:
            return None
        return stage(tool_calls)

    async def _h_build_tool_message(self, call, result, ctx):
        """产品 tool 消息形态（ensure_ascii=False 的 JSON 序列化）。"""
        tcd = ctx.scratch.get("tool_calls_dict") or []
        i = int(ctx.scratch.get("slot_index", 0))
        tool_call_id = tcd[i].get("id") if i < len(tcd) else getattr(call, "id", None)
        return {
            "role": "tool",
            "tool_call_id": tool_call_id,
            "content": json.dumps(result, ensure_ascii=False),
        }

    async def _h_on_tool_result(self, call, result, idx, ctx) -> None:
        """tool_call_done + CoWriter/CoPlanner 布局帧 → per-slot 副作用 → 槽位推进。"""
        _ok = not (isinstance(result, dict) and result.get("error"))
        await ctx.emit(_ev.ProductEvent('tool_call_done', {
            'type': 'tool_call_done', 'index': idx, 'success': _ok,
        }))
        conversation = ctx.scratch.get("conversation") or {}
        tool_name = call.function.name
        parsed_tool_args = ctx.scratch.get("parsed_tool_args")
        _cowriter = apply_cowriter_layout_after_flowdoc_tool(
            conversation, ctx.conversation_id, tool_name, parsed_tool_args, result
        )
        if _cowriter:
            await ctx.emit(_ev.ProductEvent('cowriter_layout', _cowriter, ensure_ascii=False))
        _coplanner = apply_coplanner_layout_after_flowtask_tool(
            conversation, ctx.conversation_id, tool_name, parsed_tool_args, result
        )
        if _coplanner:
            await ctx.emit(_ev.ProductEvent('coplanner_layout', _coplanner, ensure_ascii=False))
        post = ctx.scratch.get("post_tool_slot")
        if post is not None:
            post(call.function.name, result)
        ctx.scratch["_dispatch_slot"] = int(ctx.scratch.get("_dispatch_slot", 0)) + 1

    async def _h_on_step_end(self, ctx) -> None:
        """tool 步收尾：skill/vision 注入、边界 drain、逐步保存（闭包）+ 帧发射。"""
        s = ctx.scratch
        if not s.get("had_tools"):
            return
        fin = s.get("finish_tool_step")
        if fin is None:
            return
        out = fin() or {}
        _te_sse = s.get("task_event_sse")
        for _te in out.get("task_events") or []:
            if _te_sse is not None:
                await ctx.emit(_te_sse(_te))
        _inj_sse = s.get("user_injection_sse")
        for _inj in out.get("user_injections") or []:
            if _inj_sse is not None:
                await ctx.emit(_inj_sse(_inj))
        if out.get("history_revision"):
            await ctx.emit(_ev.ProductEvent('history_revision', out["history_revision"], ensure_ascii=False))
        # step_complete 之前补一帧"思考中"（inline 16269：刷新后仍见思考态）
        await ctx.emit(_ev.ReasoningDelta(phase="start"))
        # 真实进展 → 清零 resume_count，避免长会话被自动 resume 上限误杀（inline 17454）
        note = s.get("note_run_progress")
        if note is not None:
            note()

    async def _h_on_cancelled(self, ctx) -> None:
        """取消收尾：流中/派发中 → 打断快照；步顶干净态 → 帧发射层简单尾注。"""
        s = ctx.scratch
        snap = s.get("persist_cancel_snapshot")
        if snap is not None and (
            s.get("_in_dispatch")
            or s.get("assistant_message")
            or s.get("reasoning_message_content")
            or s.get("_accumulated_tool_calls")
        ):
            snap()
            return
        # 步顶干净态：补打断尾注 + 落库（原基类 on_cancelled 体）
        run_hooks = s.get("run_hooks")
        conversation = s.get("conversation", {})
        ctx.messages.append({"role": "assistant", "content": CHAT_INTERRUPT_MARK})
        ctx.llm_messages.append({"role": "assistant", "content": CHAT_INTERRUPT_MARK})
        if run_hooks is not None:
            run_hooks.persist_after_interrupt(conversation, ctx.messages)

    @staticmethod
    def _tool_calls_to_dict(tool_calls):
        """累积的 tool_call 对象 → OpenAI dict 形态（与内联「转换tool_calls为字典格式」1:1）。"""
        out = []
        for tc in tool_calls:
            if hasattr(tc, 'function'):
                out.append({
                    "id": tc.id if hasattr(tc, 'id') else f"call_{uuid.uuid4().hex[:8]}",
                    "type": tc.type if hasattr(tc, 'type') else "function",
                    "function": {
                        "name": tc.function.name if hasattr(tc.function, 'name') else "",
                        "arguments": tc.function.arguments if hasattr(tc.function, 'arguments') else "{}",
                    },
                })
            else:
                out.append({
                    "id": f"call_{uuid.uuid4().hex[:8]}",
                    "type": "function",
                    "function": {
                        "name": tc.name if hasattr(tc, 'name') else "",
                        "arguments": tc.arguments if hasattr(tc, 'arguments') else "{}",
                    },
                })
        return out

    async def _h_build_assistant_message(self, text, reasoning, tool_calls, ctx):
        """assistant 轮成型：纯文本轮（与 _assistant_with_reasoning 闭包 1:1）或
        工具调用轮（content=text or None + OpenAI dict tool_calls），键序一致。"""
        s = ctx.scratch
        r = (reasoning or "").strip()
        _rs, _re = s.get("reasoning_started_ts"), s.get("reasoning_ended_ts")
        chat_run_id = s.get("chat_run_id", "")
        last_meta = s.get("last_call_meta")

        def _add_reasoning(d):
            if r:
                d["reasoning_content"] = reasoning
                if _rs is not None and _re is not None and _re >= _rs:
                    d["reasoning_seconds"] = round(_re - _rs, 2)

        if tool_calls:
            d = {"role": "assistant", "content": text if text else None}
            _add_reasoning(d)
            d["tool_calls"] = self._tool_calls_to_dict(tool_calls)
            if chat_run_id and d.get("run_id") is None:
                d["run_id"] = chat_run_id
        else:
            d = {"role": "assistant", "content": text or "", "run_id": chat_run_id}
            _add_reasoning(d)
        if last_meta:
            d.setdefault("metadata", {})["llm"] = last_meta
        return d

    async def _h_on_turn_end(self, ctx) -> TurnDecision:
        """无工具步末的续跑判定：turn-end drain（任务事件）→ 待发队列 → AUTO。"""
        s = ctx.scratch
        run_hooks = s.get("run_hooks")
        conversation = s.get("conversation", {})
        assistant_text = s.get("assistant_message", "")
        reasoning_text = s.get("reasoning_message_content", "")

        if run_hooks is not None:
            drained = run_hooks.try_drain_at_turn_end(
                conversation, ctx.messages, ctx.llm_messages,
                assistant_text=assistant_text, reasoning_text=reasoning_text,
            )
            if drained:
                _te_sse = s.get("task_event_sse")
                for _te in drained:
                    try:
                        if _te_sse is not None:
                            await ctx.emit(_te_sse(_te))
                    except Exception:
                        pass
                return TurnDecision.keep_going()

        try_continue = s.get("try_continue_with_send_queue")
        if try_continue is not None:
            consumed = try_continue(assistant_text, reasoning_text)
            if consumed:
                _sq_sse = s.get("send_queue_trigger_sse")
                try:
                    if _sq_sse is not None:
                        await ctx.emit(_sq_sse(consumed))
                except Exception:
                    pass
                return TurnDecision.keep_going()

        return TurnDecision.auto()

    async def _h_finalize(self, ctx, reason: str) -> None:
        """post-loop 收束：调度记忆蒸馏后台任务（RunLifecycleHooks 适配）。"""
        run_hooks = ctx.scratch.get("run_hooks")
        final_conversation = ctx.scratch.get("final_conversation")
        final_messages = ctx.scratch.get("final_messages")
        if run_hooks is None or final_conversation is None or final_messages is None:
            return
        run_hooks.schedule_memory_steward_post_loop(
            final_conversation=final_conversation,
            final_messages=final_messages,
            bound_agent=ctx.scratch.get("bound_agent", ""),
            model_for_user=ctx.scratch.get("model_for_user", ""),
            chat_run_id=ctx.scratch.get("chat_run_id", ""),
            _extract_text_from_message_content=_extract_text_from_message_content,
        )

    async def _h_on_loop_end(self, ctx) -> None:
        """run 收尾：最终落库/usage_runs/标题 agent（闭包）→ usage 帧（终帧之前）。"""
        fin = ctx.scratch.get("finish_run")
        if fin is not None:
            await fin()
        final_conversation = (ctx.scratch.get("final_conversation")
                              or ctx.scratch.get("conversation") or {})
        try:
            _us = final_conversation.get("usage_stats")
        except Exception:
            _us = None
        if _us:
            _ur_last = None
            try:
                _ur_list = final_conversation.get("usage_runs")
                if isinstance(_ur_list, list) and _ur_list:
                    _ur_last = _ur_list[-1]
            except Exception:
                _ur_last = None
            await ctx.emit(_ev.ProductEvent('usage', {
                'type': 'usage', 'usage_stats': _us, 'usage_run': _ur_last,
                'conversation_id': ctx.conversation_id,
            }))

    # ── 过渡期主循环（Run 统一第 8 步第一刀）────────────────────────────────
    #
    # AgentLoop.run() 的**忠实移植**：生产 chat_v2 的步循环自此住在产品 Runner 上，
    # 钩子调用点全部经 `_hook(self.hooks, ...)` —— 第 8 步的逐条搬迁就是把这些调用点
    # 换成本类方法体（每换一条跑一次 golden）。与 AgentLoop 的差异仅两处，均为
    # 生产固定配置的内联：raise_llm_errors 恒 True（LLM 异常上抛给宿主归类）、
    # tools 恒 None（schemas 恒空，请求由钩子 build_request 构造）。
    #
    # 形态仍是 pull（异步生成器）而非内核 Runner 的 emit：golden 采样点在宿主
    # `_sse_serialize`，保持 pull 才能逐条搬迁逐次对拍。全部搬完后（第 9 步）
    # 再翻成 emit 形态并删除本方法。

    async def run_events(
        self,
        *,
        llm: Any,
        executor: Any,
        context: Any,
        cancel_check: Any = None,
        max_steps: int = -1,
    ) -> AsyncIterator[Any]:
        hooks = self.hooks or NoOpHooks()
        ctx = context
        messages = ctx.messages
        # 双列表：产品维护独立的 LLM 投影列表时，循环追加的每一轮同步镜像进去。
        llm_messages = ctx.llm_messages if ctx.llm_messages is not None else messages

        def _append_turn(msg: dict) -> None:
            messages.append(msg)
            if llm_messages is not messages:
                llm_messages.append(msg)

        # loop-start seam（产品：context_projection_l1 / 标题入场帧）
        await self._h_on_loop_start(ctx)
        for event in ctx.drain_events():
            yield event

        step = 0
        while True:
            if max_steps >= 0 and step >= max_steps:
                yield _ev.LoopFinished(reason="max_steps")
                await self._h_finalize(ctx, "max_steps")
                return
            if await _cancelled(cancel_check):
                await self._h_on_cancelled(ctx)
                yield _ev.Cancelled()
                return
            ctx.step = step

            # 0) step plan：常态 / skip-LLM（恢复 + 桥接）/ 停止
            plan = await self._h_before_step(ctx)
            for event in ctx.drain_events():
                yield event
            if plan.action is StepAction.STOP:
                yield _ev.LoopFinished(reason=plan.reason or "stop")
                await self._h_finalize(ctx, plan.reason or "stop")
                return

            if plan.action is StepAction.SKIP_LLM:
                # 产品已把 assistant.tool_calls 轮补进历史；这里只管派发。
                tool_calls = list(plan.tool_calls)
            else:
                # 1) 构造本步 completion 请求（产品钩子构造；None 时内核兜底）
                req = await self._h_build_request(ctx)
                for event in ctx.drain_events():  # e.g. step_timings
                    yield event
                if req is None:
                    req = {"messages": messages, "stream": True}
                # LLM 异常上抛（生产恒 raise_llm_errors=True）：宿主自己的错误
                # 处理归类、落库并发它的错误帧。
                stream = await llm.acompletion(**req)

                # 2) 流解析为结构化事件（产品可改写）
                acc = _StreamAccumulator()
                async for chunk in stream:
                    # raw-chunk seam：usage / finish_reason / 供应商私有字段 + 延迟打点
                    await self._h_on_chunk(chunk, ctx)
                    for e in ctx.drain_events():
                        yield e
                    # 逐 chunk 取消探测：流中途设了取消标记就停，不再排空上游 token
                    if await _cancelled(cancel_check):
                        await self._h_on_cancelled(ctx)
                        yield _ev.Cancelled()
                        return
                    for event in acc.feed(chunk):
                        event = await self._h_on_event(event, ctx)
                        # 先 drain 再发流事件：钩子见到 delta 时 staged 的帧
                        #（如首 token 计时）逻辑上先于它
                        for e in ctx.drain_events():
                            yield e
                        if event is not None:
                            yield event

                # 流结束：per-step 记账 seam（usage / 耗时 / 调用元信息），
                # 先于 assistant 轮成型与落位
                await self._h_on_stream_end(ctx)
                for event in ctx.drain_events():
                    yield event

                # 3) 落 assistant 轮（产品可重塑）
                tool_calls = acc.tool_calls()
                assistant_msg = await self._h_build_assistant_message(
                    acc.text, acc.reasoning, tool_calls, ctx
                )
                if assistant_msg is None:
                    assistant_msg = {"role": "assistant", "content": acc.text or ""}
                    if acc.reasoning:
                        assistant_msg["reasoning_content"] = acc.reasoning
                    if tool_calls:
                        assistant_msg["tool_calls"] = [_tc_to_openai(tc) for tc in tool_calls]
                _append_turn(assistant_msg)

            # 3.5) 派发预备：产品可改写整个派发列表（如闭包工具前插 open_tool_packages）
            # 并做派发前落库。上面的 assistant 轮已由 build_assistant_message 同步该改写。
            prepared = await self._h_prepare_dispatch(tool_calls, ctx)
            for event in ctx.drain_events():
                yield event
            if prepared is not None:
                tool_calls = list(prepared)

            # 全部调用先行通告（参数完整 → waiting 态）：产品契约是 ready 帧全部
            # 先于任何执行
            for idx, call in enumerate(tool_calls):
                yield _ev.ToolCallReady(idx, call.function.name, call.function.arguments)

            # 4) 逐个派发
            for idx, call in enumerate(tool_calls):
                if await _cancelled(cancel_check):
                    await self._h_on_cancelled(ctx)
                    yield _ev.Cancelled()
                    return

                gate = await self._h_before_tool(call, ctx)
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
                    # dispatch-start 帧（产品 tool_start / 流打开标记）
                    await self._h_on_tool_executing(run_call, idx, ctx)
                    for event in ctx.drain_events():
                        yield event
                    # 流式派发：执行器可经 ctx.stream_sink(delta) 增量输出，
                    # 每个 delta 成为一条 ToolResultDelta；非流式执行器不触 sink。
                    async for event, result in self._dispatch_streaming(executor, run_call, ctx, idx):
                        if event is not None:
                            yield event

                    # 执行后交互：工具可能要求用户拍板（ask_user_question / 敏感复核）。
                    # 产品要么挂起本轮，要么原地阻塞等待（轮询 + 心跳帧）并解出结果。
                    plan = await self._h_after_execute(run_call, result, idx, ctx)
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

                result = await self._h_after_tool(call, result, ctx)
                for event in ctx.drain_events():
                    yield event

                tool_msg = await self._h_build_tool_message(call, result, ctx)
                if tool_msg is None:
                    tool_msg = {
                        "role": "tool",
                        "tool_call_id": getattr(call, "id", None),
                        "content": _result_to_content(result),
                    }
                _append_turn(tool_msg)
                ok = not (isinstance(result, dict) and result.get("error"))
                yield _ev.ToolResult(idx, call.function.name, result, ok=ok)
                # dispatch-done 帧（产品 tool_call_done）
                await self._h_on_tool_result(call, result, idx, ctx)
                for event in ctx.drain_events():
                    yield event

            # 5) step end（产品：history_revision / vision-inject / step 帧）
            had_tools = bool(tool_calls)
            ctx.scratch["had_tools"] = had_tools
            await self._h_on_step_end(ctx)
            for event in ctx.drain_events():
                yield event
            if had_tools:
                yield _ev.StepCompleted(step)

            # 6) turn end：续跑同一 run 或收束
            decision = await self._h_on_turn_end(ctx)
            for event in ctx.drain_events():
                yield event
            if decision.should_continue(had_tools):
                step += 1
                continue
            # loop-end seam：终帧之前（产品：usage）
            await self._h_on_loop_end(ctx)
            for event in ctx.drain_events():
                yield event
            yield _ev.LoopFinished(reason=decision.reason or "stop")
            await self._h_finalize(ctx, decision.reason or "stop")
            return

    async def _dispatch_streaming(self, executor: Any, call: Any, ctx: Any, idx: int):
        """一次带流式支持的工具执行（AgentLoop._dispatch 的移植）。

        执行器经 ``ctx.stream_sink`` 每推一个 delta 便 yield 一条
        ``(ToolResultDelta, None)``，收尾 yield ``(None, result)`` 携带返回值。
        """
        q: asyncio.Queue = asyncio.Queue()
        tctx = ToolContext(
            user_id=ctx.user_id,
            conversation_id=ctx.conversation_id,
            function_name=call.function.name,
            tool_domains=[],
            client_ip=ctx.client_ip,
            request_id=ctx.request_id,
            stream_sink=q.put_nowait,
            agent_ctx=ctx,
        )

        async def _exec_task():
            try:
                return await executor.execute(call, tctx)
            finally:
                q.put_nowait(_STREAM_END)

        task = asyncio.create_task(_exec_task())
        while True:
            delta = await q.get()
            if delta is _STREAM_END:
                break
            yield _ev.ToolResultDelta(idx, delta), None
        try:
            result = await task
        except Exception as e:
            logger.exception("flops runner: tool %s failed", call.function.name)
            result = {"error": str(e)}
        yield None, result


__all__ = ["FlopsRunner"]
