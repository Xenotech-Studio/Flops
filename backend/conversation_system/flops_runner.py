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
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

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
    format_message_metadata,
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
from .chatv2_run import get_run_store
from .store import (
    pending_send_queue_key,
    pending_task_events_key,
    pop_send_queue_head,
    update_root_meta_active_summary_id,
)
from .task_events import (
    _drain_pending_task_events_into_messages,
    drain_task_events_at_chat_entry,
    send_queue_trigger_sse,
    task_event_injection_sse,
)
from .interrupt_helpers import set_pending_user_interaction
from usage_system.metering import (
    ConversationUsageTracker,
    build_llm_call_meta,
    extract_context_cache_stats_from_usage,
    parse_usage_from_chunk_or_response,
    reset_conversation_usage_tracker,
    set_conversation_usage_tracker,
    stream_extra_kwargs_for_usage,
)
from flops_agent.context import AgentContext
from llm_system import error_reporting as _err_report
try:
    from common.proxy_config import llm_proxy_env_for_model
except Exception:
    class llm_proxy_env_for_model:  # type: ignore[no-redef]
        """proxy_config 不可用时的 no-op 兜底（与 server 同款）。"""
        def __init__(self, _model_id: str): ...
        def __enter__(self): return self
        def __exit__(self, *_a): return None
from flops_agent.loop import (
    _STREAM_END,
    _StreamAccumulator,
    _cancelled,
    _hook,
    _result_to_content,
    _tc_to_openai,
)
from llm_system.auxiliary_model import get_litellm_api_key, get_litellm_model_and_kwargs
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
    build_llm_messages_with_read_pages_display_stripped,
    strip_image_url_parts_for_nonvision_model,
)

# ── driver 工厂依赖（原 server 绑定原样解析）──
from agentf_system.storage import (
    ensure_user_has_at_least_one_agentf_soul,
    is_valid_bound_agent_id,
    list_agentf_soul_agent_ids,
    resolve_conversation_bound_agent_id,
    ensure_agent_soul_file_exists,
    get_agent_memory_system_section_text,
    get_soul_text_for_agent,
)
from common.json_repair import _json_brackets_balanced, _try_repair_unquoted_json_values
from conversation_system import run_finalize as _run_finalize
from conversation_system.compress import (
    await_context_compaction_if_past_hard_limit,
    build_context_projection_l1_for_api,
    build_llm_messages_with_context_projection,
    estimate_tokens,
    repair_stale_context_summary,
    schedule_async_compaction_if_idle,
)
from conversation_system.run_hooks import RunLifecycleHooks
from memory_system.steward import run_memory_steward_after_turn_sync
from tools.memory_steward import _run_memory_steward_background_serialized
from conversation_system.interrupt_helpers import (
    apply_resume_user_interaction,
    clear_pending_user_interaction as _clear_pending_user_interaction,
    get_pending_user_interaction as _get_pending_user_interaction,
)
from conversation_system.run_finalize import prepare_history_revision_sse_after_tool_step_save as _prepare_history_revision_sse_after_tool_step_save
from conversation_system.store import patch_conversation_root_meta, pop_root_meta_skill_user_injection
from conversation_system.task_events import _drain_pending_task_events_into_messages, _drain_pending_user_injections_into_messages
from helpers.model_config import MODEL_PRICE_REFERENCE, get_conversation_model
from llm_system.auxiliary_model import get_auxiliary_model_id as _get_auxiliary_model_id
from llm_system.prompts import (
    _LLM_EXECUTOR_SELECTION_POLICY,
    _LLM_RUNTIME_GLOSSARY,
    build_chat_system_prompt_content,
    build_platform_system_body_for_memory_dedupe,
    build_runtime_context_dict,
)
from tools import sensitive_decision as _sens_dec
from tools.chat_dispatch import (
    _flops_llm_client,
    _flops_tool_executor,
    _merge_tool_result_chunk_delta,
    execute_tool,
)
from tools.chat_toolset import (
    _compute_auto_open_tool_packages_prefix_plan,
    _merge_opened_and_skill_overlay,
    _merge_silent_on_executor_basic_for_invoke_skill_tool_calls,
    _normalize_workspace_skills_list,
    build_available_tools_for_chat,
)
from tools.executor_memory import _load_executor_memory
from tools.executor_routing import _list_online_local_executors
from tools.executor_workspace import _get_workspace_root_for_local_tool_session
from tools.message_normalize import (
    _append_conversation_attachment,
    _build_agent_vision_inject_user_message,
    _expand_ref_markers_in_assistant,
    _extract_agent_vision_attachment_from_local_read_file_result,
    _maybe_enqueue_video_preview,
    _session_default_device_id_for_prompt,
    _touch_conversation_mentioned_device,
)
from tools.registry import (
    get_available_domains,
    get_opened_package_prompts,
    get_tool_catalog_json,
)
from tools.sensitive_review import _should_skip_local_exec_sensitive_scan, wait_sensitive_review_decision
from tools.title_agent import _suggest_conversation_title_sync
from tools.tool_defs import SENSITIVE_REVIEW_WAIT_SECONDS
from types import SimpleNamespace
from usage_system.aggregation import accumulate_user_usage_for_request
from usage_system.metering import merge_usage_stats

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


def stage_ask_user_question(runner, ctx, tool_index, tool_calls_dict) -> None:
    """ask_user_question 挂起预备（原 _FlopsAgentHooks._stage_ask_user_question）。

    写 runner 态：aq_questions / aq_suspend_tcid / aq_suspend / aq_events；
    写 redis pending 记录 + APNs 提醒；SUSPEND 模式下截断尾部 tool_calls、落 PUI
    标记并保存会话。"""
    result = runner.current_tool_result
    if not (isinstance(result, dict) and result.get("status") == "presented"
            and isinstance(result.get("questions"), list) and result.get("questions")):
        return

    aq_questions = result.get("questions")
    aq_key = _get_ask_user_question_key(ctx.user_id, ctx.conversation_id)
    redis_client_user = app_state.redis_client_user

    runner.aq_questions = aq_questions
    runner.aq_suspend_tcid = tool_calls_dict[tool_index]['id']
    runner.aq_suspend = False
    runner.aq_events = []

    redis_client_user.set(aq_key, json.dumps({
        "status": "pending",
        "questions": aq_questions,
        "tool_index": tool_index,
        "created_at": datetime.now().isoformat(),
    }), ex=(SUSPENDED_USER_INPUT_TTL_SECONDS
            if (SUSPEND_RESUME_USER_INPUT and not runner.bridge_subagent_ctx)
            else ASK_USER_QUESTION_TTL_SECONDS))

    runner.aq_events.append(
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
    if SUSPEND_RESUME_USER_INPUT and not runner.bridge_subagent_ctx:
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
            "run_id": (runner.chat_run_id or ""),
            "created_at": datetime.now().isoformat(),
            "msg_count_at_suspend": len([_m for _m in ctx.messages if isinstance(_m, dict)]),
        })

        try:
            conversation = (runner.conversation or {})
            _conversation_store.merge_meta(conversation, ctx.user_id, ctx.conversation_id)
            conversation["messages"] = ctx.messages
            conversation["updated_at"] = datetime.now().isoformat()
            _conversation_store.save(ctx.user_id, ctx.conversation_id, conversation)
        except Exception as _susp_e:
            logger.warning(f"[{ctx.request_id}] suspend(ask) save failed: {_susp_e}")

        runner.aq_suspend = True
        runner.aq_events.append(
            _ev.Suspended({'kind': 'ask_user_question', 'tool_name': 'ask_user_question',
                          'index': tool_index, 'done': True})
        )


def stage_safety_review(runner, ctx, tool_index, tool_calls_dict, tool_name,
                        parsed_tool_args, command_text, cwd_text,
                        matched_rules, local_decision, local_reason, local_advice,
                        executor_ctx, llm_messages) -> None:
    """敏感命令审核 + staging（原 _FlopsAgentHooks._stage_safety_review）。

    写 ctx.scratch：safety_review / safety_review_events / safety_suspend /
    safety_rejected / safety_autoapproved（need_confirm 阻塞等待时另写
    safety_review_id）。"""
    import tools.sensitive_review as _sr

    redis_client_user = app_state.redis_client_user
    runner.safety_review = None
    runner.safety_review_events = []
    runner.safety_suspend = False
    runner.safety_rejected = False
    runner.safety_autoapproved = False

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
    runner.safety_review = safety_review

    runner.safety_review_events.append(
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
        result = runner.current_tool_result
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
        runner.safety_review_events.append(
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
                "run_id": (runner.chat_run_id or ""),
                "created_at": now,
                "msg_count_at_suspend": len([_m for _m in ctx.messages if isinstance(_m, dict)]),
            })
            try:
                conversation = (runner.conversation or {})
                _conversation_store.merge_meta(conversation, ctx.user_id, ctx.conversation_id)
                conversation["messages"] = ctx.messages
                conversation["updated_at"] = datetime.now().isoformat()
                _conversation_store.save(ctx.user_id, ctx.conversation_id, conversation)
            except Exception as _susp_e:
                logger.warning(f"[{ctx.request_id}] suspend(sensitive) save failed: {_susp_e}")

            runner.safety_suspend = True
            runner.safety_review_events.append(
                _ev.Suspended({'kind': 'sensitive_review', 'review_id': review_id,
                              'tool_name': tool_name, 'index': tool_index, 'done': True})
            )
            return

        # 阻塞等待模式：循环轮询用户决定
        runner.safety_review_id = review_id
        return

    if review_decision == "dangerous_without_confirm":
        runner.safety_rejected = True
    else:
        runner.safety_autoapproved = True



class RunTimeline:
    """一次调用的耗时刻度（原 _chatv2_execute 四个计时闭包）。

    mark() 逐标签记相对起点的毫秒；三个派生口径与历史闭包逐字一致：
    ttft = LLM 请求发出 → 首 token；thinking = 首思考 token → 首正文 token
    （任一缺失返 None，前端据此不显示）；text = 首正文（缺则首 token）→ step_end。
    """

    def __init__(self, enabled: bool = True):
        self.t0 = time.monotonic()
        self.enabled = enabled
        self.timings: Dict[str, int] = {}

    def mark(self, label: str) -> None:
        if self.enabled:
            self.timings[label] = int((time.monotonic() - self.t0) * 1000)

    def ttft_ms(self) -> int:
        _t_chunk = self.timings.get("first_stream_chunk")
        _t_await = self.timings.get("llm_call_await_start")
        if _t_chunk is None or _t_await is None:
            return 0
        return max(0, _t_chunk - _t_await)

    def thinking_ms(self) -> Optional[int]:
        _t_think = self.timings.get("first_thinking_chunk")
        _t_text = self.timings.get("first_text_chunk")
        if _t_think is None or _t_text is None:
            return None
        return max(0, _t_text - _t_think)

    def text_generation_ms(self) -> int:
        _t_end = self.timings.get("step_end")
        _t_text = self.timings.get("first_text_chunk") or self.timings.get("first_stream_chunk")
        if _t_end is None or _t_text is None:
            return 0
        return max(0, _t_end - _t_text)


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
        self._init_chat_state()

    def _init_chat_state(self) -> None:
        """一轮 chat 的全部产品状态（原 97 个 scratch 字符串键，Phase B 溶为实例属性）。

        scratch 字符串键已**全部溶解**（最后三键 ``acc_partial`` /
        ``_tool_started_at`` / ``tool_domains_current`` 随 ``_execute_tool_slot``
        收编而入 self）；``self.scratch`` 与 ``_HookContext.scratch`` 仅为
        测试装载器兼容保留，运行期空置。"""
        # ── 请求级依赖（工厂 attach 时注入）───────────────────────────────
        self.chat_run_id = ""
        self.conversation: Dict[str, Any] = {}
        self.run_hooks: Any = None
        self.request_start_time = 0.0
        self.mark_timing: Any = None
        self.step_timings: Any = None
        self.timing_enabled = False
        self.tts_synth: Any = None
        self.usage_session: Any = None
        self.compute_ttft_ms: Any = None
        self.compute_thinking_ms: Any = None
        self.compute_text_generation_ms: Any = None
        self.timeline: Any = None
        self.thinking_strength_request: Any = None
        self.bound_agent = ""
        self.model_for_user = ""
        self.msgs_before_context_cache: Any = None
        self.context_projection_l1: Any = None
        self.user_id = ""
        self.conversation_id = ""
        self.conv_key = ""
        self.chat_messages: List[Dict[str, Any]] = []      # 基类 messages 是 session 属性视图，故用别名
        self.llm_messages: List[Dict[str, Any]] = []
        self.agent_ctx: Any = None
        self.client_ip = ""
        self.active_device_id: Any = None
        self.regenerate = False
        self.continue_agent = False
        self.background_trigger = False
        self.inject_zwsp_user_for_llm = False
        self.resume_user_interaction: Any = None
        self.request_body: Dict[str, Any] = {}
        self.flops_auth = ""
        self.primary_cc = 0
        self.tools_cc = 0
        self.main_model_for_compress = ""
        self.usage_stats_at_request_start: Any = None
        self.primary_tok: Any = None
        self.tools_tok: Any = None
        self.stream_initial_title: Any = None
        self._session_log: Any = None
        self.max_steps = -1
        # ── 每步 LLM 流累积态（_k_prepare_step 每步复位）─────────────────
        self.assistant_message = ""
        self.reasoning_message_content = ""
        self.reasoning_started_ts: Any = None
        self.reasoning_ended_ts: Any = None
        self._stream_finish_reason: Any = None
        self._last_step_usage: Any = None
        self._last_stream_usage_raw: Any = None
        self._accumulated_tool_calls: List[Any] = []
        self.last_call_meta: Any = None
        self.call_messages: Any = None
        self.request_params: Any = None
        self.omit_tools_for_vision = False
        self.had_tools = False
        self._step_started_at: Any = None
        # ── 每步计时打点标志 ─────────────────────────────────────────────
        self.timings_stream: Any = None
        self.timings_final: Any = None
        self._timing_stream_emitted = False
        self._timing_step_emitted = False
        self._timing_final_staged = False
        self._timing_final_emitted = False
        self.timing_kw_built_marked = False
        self._ts_await_marked = False
        self._ts_first_chunk_marked = False
        self._ts_first_thinking_ms_marked = False
        self._ts_step_end_marked = False
        self._ts_substantive_marked = False
        # ── 工具目录（每步刷新）─────────────────────────────────────────
        self.available_tools: Any = None
        self._opened_packages: List[str] = []
        self._skill_overlay: List[str] = []
        # ── dispatch 槽位态 ──────────────────────────────────────────────
        self.tool_calls_dict: List[Dict[str, Any]] = []
        self.assistant_msg: Any = None
        self._dispatch_slot = 0
        self._in_dispatch = False
        self.slot_index = 0
        self.tool_name: Any = None
        self.parsed_tool_args: Any = None
        self.tool_args_text: Any = None
        self.tool_args_malformed = False
        self.tool_args_fail_kind: Any = None
        self.tool_args_parse_err: Any = None
        self.flops_authorization: Any = None
        self.current_tool_result: Any = None
        self.tool_message_content: Any = None
        self.skip_kind: Any = None
        self.pending_agent_vision_attachments: List[Any] = []
        self.pending_skill_user_injections: List[Any] = []
        self.tool_domains_current: Any = None
        self.acc_partial: Any = None
        self._tool_started_at: Any = None
        self.resume_dispatch_only_this_step = False
        # ── ask_user_question / 敏感审核 staging ─────────────────────────
        self.aq_questions: Any = None
        self.aq_suspend_tcid: Any = None
        self.aq_suspend = False
        self.aq_events: List[Any] = []
        self.ask_poll: Any = None
        self.ask_timeout_result: Any = None
        self.safety_review: Any = None
        self.safety_review_events: List[Any] = []
        self.safety_review_id: Any = None
        self.safety_suspend = False
        self.safety_suspend_marker: Any = None
        self.safety_rejected = False
        self.safety_autoapproved = False
        self.safety_result: Any = None
        self.safety_stage: Any = None
        self.safety_poll: Any = None
        self.safety_keepalive: Any = None
        self.safety_timeout: Any = None
        self.safety_timeout_result: Any = None
        # ── 桥接 / 续跑 ─────────────────────────────────────────────────
        self.bridge_subagent_ctx: Any = None
        self.auto_ask_pending_questions: Any = None
        self.auto_continue_subagent: Any = None
        # ── 收尾 ─────────────────────────────────────────────────────────
        self.final_conversation: Any = None
        self.final_messages: Any = None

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

    # ── emit 形态（Run 统一第 9 步翻转）：内核 drive() 直接驱动本类 ────────────
    #
    # drive() = accept_query（no-op）→ on_loop_start（默认）→ loop（下面这份，
    # 原 _ChatV2PipeRunner.loop 逐句等价）→ finalize（no-op）→ run.finish。

    async def accept_query(self) -> None:
        """no-op：贡献已由 conversation_system.contribution 在端点侧落位并持久化
        （含附件 isMeta / 首条标题 / 设备绑定的产品语义）。基类会把 query.content
        再追加一遍，绝不能走；贡献落位迁入 Runner 后恢复基类语义。"""
        return None

    async def finalize(self, status: RunStatus) -> None:
        """no-op：产品收尾在 _generate_events（_h_finalize / run_teardown）里；
        内核默认 finalize 的落库与记忆蒸馏在 chat 形态下不适用。"""
        return None

    async def loop(self) -> RunStatus:
        """chat_v2 执行体（原 _ChatV2PipeRunner.loop 逐句等价）：prelude → 事件流
        序列化 emit → finally 先 tts 收尾、再 ``run.finish()``、再 teardown ——
        SIGTERM cancel 路径下 finish 内的 await 再抛 CancelledError 时 teardown
        不执行（密钥登记留给 recovery，设计如此，勿对 BaseException 强行兜底）。"""
        self._bind_request_facts()
        # 服务端驱动 TTS：本 run 的合成器（懒启动；无音频订阅者 / 未配置 / 出错则
        # 自停用，绝不连火山也绝不触碰 LLM 生成）。feed()/finish() 同步非阻塞。
        try:
            from tts_system.audio_broker import make_run_synthesizer
            self.tts_synth = make_run_synthesizer(
                self.user_id, self.conversation_id, self.chat_run_id,
                k_conv=(self.keys or {}).get("k_conv"),
            )
        except Exception:
            self.tts_synth = None
        try:
            for _pc in self._prelude_frames():
                await self.emit(_pc)
            async for _chunk in _sse_serializer(self._generate_events()):
                await self.emit(_chunk)
        except Exception as exc:
            fallback = f"data: {json.dumps({'content': '', 'error': str(exc), 'done': True})}\n\n"
            await self.emit(fallback)
        finally:
            # 文本流收尾：通知合成器把残余半句合成完并结束会话（同步非阻塞、幂等）。
            # 放在 run.finish() 之前，确保即便 run.finish() 抛（reload cancel）也已通知。
            if self.tts_synth is not None:
                try:
                    self.tts_synth.finish()
                except Exception:
                    pass
            await self.run.finish()
            await self._teardown_run()
        return RunStatus.DONE

    def _derive_wire_tail_placeholder(self) -> bool:
        """续写口径（continue / reload 续跑）且历史尾部是**不带 tool_calls 的半截
        assistant** → 对 LLM 的 wire 末尾补一条 ZWSP 合成 user（只进 wire 不落库）。
        排除 assistant.tool_calls：那条之后正常会跟 tool result，再注 ZWSP 会被夹进
        tool 段尾巴，DeepSeek 会字面读成「用户发空消息」。"""
        internal_resume = bool(
            str((self.request_body or {}).get("internal_resume_run_id") or "").strip()
        )
        if not (self.continue_agent or internal_resume):
            return False
        messages = self.chat_messages or []
        i = len(messages) - 1
        while i >= 0 and messages[i].get("role") == "user" and messages[i].get("isMeta"):
            i -= 1
        if i < 0:
            return False
        tail = messages[i]
        return tail.get("role") == "assistant" and not tail.get("tool_calls")

    async def _generate_events(self):
        """一轮 chat 的事件流（原 server.generate_response 整体迁入）：
        pre-loop 帧（标题 / 上下文投影）→ run_events 步循环 → 错误归类 → 收尾。"""
        # regenerate timing：step 循环跨多轮 LLM call，用本生成器作用域的 guard
        # 保证首个 litellm 调用、首 thinking token、首文字 token 各只埋点 / 推送一次。
        request_id = self.request_id
        request_start_time = self.request_start_time
        conversation = self.conversation

        # 「贡献」不是 API 概念：改名帧与续写口径的 wire 占位由本轮事实自推导 ——
        # 前者取内核 Session 的 renamed 事实，后者看请求形态 + 历史尾部。
        # 必须在入口 drain（会往尾部追加 task_event isMeta user）之前定格。
        self.stream_initial_title = (
            self.session.take_renamed() if self.session is not None else None
        )
        self.inject_zwsp_user_for_llm = self._derive_wire_tail_placeholder()

        # ── pre-loop 装配（原 chat_stream 内联段，随 emit 翻转收进 Runner）──────
        _r = app_state.redis_client_user
        _bound_agent, _bound_agent_persisted = resolve_conversation_bound_agent_id(
            _r, self.user_id, self.conversation_id, conversation, redis_key=self.conv_key,
        )
        self.bound_agent = _bound_agent
        logger.info(
            f"[{request_id}] {_time_offset(request_start_time)} "
            f"逻辑 agent: {_bound_agent!r}, 绑定写回 Redis: {_bound_agent_persisted}"
        )

        # 对话内上下文压缩（可选）：与逐条 messages 共存，仅影响下方 LLM 投影。
        # 软上限：超过则异步派发压缩（已有任务则跳过）；硬上限：须排空压缩后再调主模型。
        main_model_for_compress = get_conversation_model(self.user_id, conversation)
        self.main_model_for_compress = main_model_for_compress
        # to_thread：估算构建整套 system prompt + tools schema（含若干 Redis 读）只为量
        # 尺寸，是 CPU+IO 阻塞段；repair 纯 CPU。均不卡事件循环，顺序不变（先估算后 repair）。
        _primary_sizes = await asyncio.to_thread(
            _estimate_chat_primary_system_prompt_sizes, _r, self.user_id, conversation
        )
        self.primary_cc = _primary_sizes[0] if _primary_sizes else 0
        self.primary_tok = _primary_sizes[1] if _primary_sizes else None
        _tools_sizes = await asyncio.to_thread(
            _estimate_chat_tools_schema_l1_sizes, _r, self.user_id, conversation
        )
        self.tools_cc = _tools_sizes[0] if _tools_sizes else 0
        self.tools_tok = _tools_sizes[1] if _tools_sizes else None
        self.mark_timing("estimates_done")
        _cc_dirty = await asyncio.to_thread(
            repair_stale_context_summary,
            conversation,
            primary_system_l1_chars=self.primary_cc,
            tools_schema_l1_chars=self.tools_cc,
            model_id=main_model_for_compress,
        )
        if _cc_dirty:
            try:
                update_root_meta_active_summary_id(
                    _r, self.conv_key, conversation.get("active_context_summary_id")
                )
            except Exception as _cc_save_err:
                logger.warning(
                    f"[{request_id}] {_time_offset(request_start_time)} "
                    f"context_compress repair 写回 Redis 失败: {_cc_save_err}"
                )
        hooks = RunLifecycleHooks(
            conversation_store=_conversation_store,
            redis_client_user=_r,
            user_id=self.user_id,
            conversation_id=self.conversation_id,
            request_id=request_id,
            request_start_time=request_start_time,
            get_time_offset=_time_offset,
            pending_task_events_key=pending_task_events_key,
            _drain_pending_task_events_into_messages=_drain_pending_task_events_into_messages,
            _assistant_with_reasoning=self._assistant_with_reasoning,
            schedule_async_compaction_if_idle=schedule_async_compaction_if_idle,
            await_context_compaction_if_past_hard_limit=await_context_compaction_if_past_hard_limit,
            run_memory_steward_after_turn_sync=run_memory_steward_after_turn_sync,
            _run_memory_steward_background_serialized=_run_memory_steward_background_serialized,
            key=self.conv_key,
            primary_cc=self.primary_cc,
            tools_cc=self.tools_cc,
            main_model_for_compress=main_model_for_compress,
            conversation=conversation,
        )
        self.run_hooks = hooks
        await hooks.await_compaction_pre_loop()
        await hooks.schedule_compaction_pre_loop()
        self.chat_messages = conversation.get("messages", self.chat_messages)

        # Drain 后台任务完成事件 → isMeta user 消息（conversation_system/task_events）
        drain_task_events_at_chat_entry(
            user_id=self.user_id, conversation_id=self.conversation_id,
            messages=self.chat_messages, conversation=conversation, store=_conversation_store,
            resume_user_interaction=self.resume_user_interaction,
            background_trigger=self.background_trigger,
            log_prefix=lambda: f"[{request_id}] {_time_offset(request_start_time)} ",
        )

        # to_thread：build_llm_messages 是发 LLM 前最重的同步 CPU 块（内含 repair 第 2 遍 +
        # _compute_tool_tiers + 全量 expand/读时裁剪 over 投影窗）。
        llm_messages = await asyncio.to_thread(
            build_llm_messages_with_context_projection,
            self.chat_messages,
            conversation,
            format_metadata=format_message_metadata,
            primary_system_l1_chars=self.primary_cc,
            tools_schema_l1_chars=self.tools_cc,
            model_id=main_model_for_compress,
        )
        if self.inject_zwsp_user_for_llm:
            llm_messages = list(llm_messages) + [{"role": "user", "content": "\u200b"}]
        self.llm_messages = llm_messages
        self.mark_timing("llm_messages_done")
        logger.info(f"[{request_id}] {_time_offset(request_start_time)} 准备发送给LLM的消息数量: {len(llm_messages)}")

        model_for_user = get_conversation_model(self.user_id, conversation)
        self.model_for_user = model_for_user
        usage_session = ConversationUsageTracker(MODEL_PRICE_REFERENCE)
        self.usage_session = usage_session
        _usage_ctx_token = set_conversation_usage_tracker(usage_session)
        # 主对话与管理端能力测试共用 common.proxy_config.llm_proxy_env_for_model：
        # OpenRouter 等走代理避区域锁；MiniMax / DashScope / DeepSeek / BoundlessAI / AIPrime Tech 直连。
        _llm_proxy_ctx = llm_proxy_env_for_model(model_for_user)
        _llm_proxy_ctx.__enter__()
        try:
            logger.info(f"[{request_id}] {_time_offset(request_start_time)} ========== 开始生成响应 ==========")
            logger.info(f"[{request_id}] {_time_offset(request_start_time)} 使用模型: {model_for_user}")

            # 无可用模型：用户没在 allowlist 页配置任何供应商 key，也不在官方套餐订阅组
            if not model_for_user or not str(model_for_user).strip():
                logger.error(f"[{request_id}] {_time_offset(request_start_time)} 无可用模型（用户未配 key 且非订阅）")
                error_msg = "当前没有可用模型。请到「设置 → 模型」为某个供应商配置你自己的 API Key，或联系管理员加入股东订阅。"
                yield _ev.Error(error_msg)
                return

            # 检查当前模型对应供应商的 API Key 是否已设置（BYOK：用户自配；官方套餐：后台订阅 key）
            _api_key = get_litellm_api_key(model_for_user)
            if not _api_key or not str(_api_key).strip():
                logger.error(f"[{request_id}] {_time_offset(request_start_time)} API Key 未设置（模型: {model_for_user}）")
                error_msg = "当前模型所需 API Key 未配置。若是你自己的供应商，请到「设置 → 模型」填入该供应商的 API Key；若是股东订阅，请联系管理员。"
                yield _ev.Error(error_msg)
                return

            if self.stream_initial_title is not None:
                yield _ev.ProductEvent('conversation_title', {'type': 'conversation_title', 'title': self.stream_initial_title, 'conversation_id': self.conversation_id})

            # 上下文环：此处 messages 已用 K_conv 解成真明文（chat_stream 加密分支
            # set_active_kconv → 装载解密），是算投影的**唯一正确时机**。GET 只读路径
            # 无钥匙、content 是占位符，那条已不再产出投影。客户端缓存此真投影并覆盖。
            try:
                _proj_conv = dict(conversation)
                _proj_conv["messages"] = self.chat_messages
                # to_thread：上下文环 L1 投影（含 repair 第 3 遍 + 计数）是同步 CPU；丢线程池。
                _proj_l1 = await asyncio.to_thread(
                    build_context_projection_l1_for_api,
                    _proj_conv,
                    primary_system_l1_chars=self.primary_cc,
                    tools_schema_l1_chars=self.tools_cc,
                    primary_system_l1_tokens=self.primary_tok,
                    tools_schema_l1_tokens=self.tools_tok,
                    model_id=self.main_model_for_compress or str(conversation.get("model") or ""),
                )
                _proj_l1["plaintext_available"] = True
                # 纯数字投影落库：E2E 只读 GET 无 K_conv 时据此快照直接回数字环。
                # 随本 run 末尾保存一并落 Redis 根 meta + SQLite。每次发消息都刷新一次。
                try:
                    _proj_snap = {k: v for k, v in _proj_l1.items() if k != "plaintext_available"}
                    _proj_snap["as_of"] = datetime.now().isoformat()
                    conversation["context_projection_snapshot"] = _proj_snap
                except Exception:
                    pass
                yield _ev.ProductEvent('context_projection_l1', {'type': 'context_projection_l1', 'conversation_id': self.conversation_id, 'context_projection_l1': _proj_l1}, ensure_ascii=False)
            except Exception as _proj_emit_err:
                logger.debug(
                    f"[{request_id}] context_projection_l1 SSE emit failed: {_proj_emit_err}"
                )

            # 工具调用循环（见 README How the system works）— run_events() 驱动
            _max_steps_label = "无限制" if self.max_steps < 0 else str(self.max_steps)
            logger.info(
                f"[{request_id}] {_time_offset(request_start_time)} 开始工具调用循环，最大步数: {_max_steps_label}"
            )

            # kernel 循环上下文：per-slot 数据经 scratch 只剩 dispatch 适配器三键，
            # 其余业务态全在 self（Phase B）。
            agent_ctx = AgentContext(
                user_id=self.user_id,
                conversation_id=self.conversation_id,
                request_id=request_id,
                client_ip=self.client_ip,
                messages=self.chat_messages,
                llm_messages=self.llm_messages,
            )
            self.agent_ctx = agent_ctx
            if self.run is not None and _executor_inflight_cancel is not None:
                # 打断传播到在途工具执行：stop 生效即对执行端下发 cancel_tool。
                _uid, _cid = self.user_id, self.conversation_id
                self.run.on_stop(lambda: _executor_inflight_cancel(_uid, _cid))

            async def _cancel_check() -> bool:
                # 打断入口只有 run.stop() 一个（RUN_UNIFICATION §1 修订）：store 里的
                # 意愿由内核 stop watcher 搬成内存标志，检查点零 IO 逐 chunk 读。
                return self.run is not None and self.run.stop_requested

            try:
                async for _kev in self.run_events(
                    llm=_flops_llm_client,
                    context=agent_ctx,
                    cancel_check=_cancel_check,
                    max_steps=self.max_steps,
                ):
                    if isinstance(_kev, _ev.LoopFinished):
                        try:
                            _r = app_state.redis_client_user
                            _kev.send_queue_pending = (
                                int(_r.llen(pending_send_queue_key(self.user_id, self.conversation_id)) or 0)
                                if _r else 0
                            )
                        except Exception:
                            _kev.send_queue_pending = 0
                    yield _kev
                    # 每帧后立刻让出事件循环，订阅端逐帧取走推送 → 逐 token 丝滑，不攒批
                    await asyncio.sleep(0)
            except asyncio.CancelledError:
                # chat_v2 worker task.cancel()：按阶段落打断快照 + cancelled SSE，
                # 再原样上抛让 worker 正常收尾。
                if self.run is not None and self.run.stop_requested:
                    logger.info(
                        f"[{request_id}] {_time_offset(request_start_time)} "
                        "kernel loop 被取消（chat_v2 worker cancel），落打断快照"
                    )
                    try:
                        self.drv_persist_cancel_snapshot()
                    except Exception:
                        logger.exception(f"[{request_id}] kernel 取消快照失败")
                    yield _ev.Cancelled()
                raise
            _total_dur = time.time() - request_start_time
            if _total_dur >= 60.0:
                spawn_push(apns_push_event(
                    app_state.redis_client_user, self.user_id, kind="turn_done",
                    title="Flops 已完成本轮",
                    body=f"耗时 {int(_total_dur)} 秒，可回到对话查看结果",
                    conversation_id=self.conversation_id,
                    extra={"duration_ms": int(_total_dur * 1000)},
                    dedup_ttl=120,
                ))
        except Exception as e:
            import traceback
            # 诊断字段抽取与文案归类都是纯函数，见 llm_system.error_reporting
            _pfx = f"[{request_id}] {_time_offset(request_start_time)} "
            logger.error(f"{_pfx}========== 发生错误 ==========")
            for _line in _err_report.diagnostic_lines(e):
                logger.error(_pfx + _line)
            logger.error(f"{_pfx}错误堆栈:")
            traceback.print_exc()

            _cur_model = self.model_for_user or model_for_user
            error_msg, _err_category = _err_report.classify_user_facing_error(str(e), _cur_model)
            _log = logger.warning if _err_report.is_expected_category(_err_category) else logger.error
            _log(f"{_pfx}错误归类: {_err_category} — {error_msg.splitlines()[0]}")
            yield _ev.Error(error_msg)
            total_duration = time.time() - request_start_time
            logger.info(f"[{request_id}] {_time_offset(request_start_time)} ========== 错误处理完成 ==========")
            logger.info(f"[{request_id}] {_time_offset(request_start_time)} 总耗时: {total_duration:.2f}秒")

            # 失败/异常推送：不卡耗时阈值，被中途打断的对话用户更需要被叫回来
            spawn_push(apns_push_event(
                app_state.redis_client_user,
                self.user_id,
                kind="turn_failed",
                title="Flops 本轮中断",
                body=(error_msg[:80] + "…") if isinstance(error_msg, str) and len(error_msg) > 80 else (error_msg or "本轮对话发生错误"),
                conversation_id=self.conversation_id,
                extra={"duration_ms": int(total_duration * 1000)},
                dedup_ttl=60,
            ))
        finally:
            reset_conversation_usage_tracker(_usage_ctx_token)
            if getattr(self, "_session_log", None) is not None:
                try:
                    self._session_log.close()
                except Exception:
                    pass
            _llm_proxy_ctx.__exit__(None, None, None)

    def _assistant_with_reasoning(self, content: str) -> dict:
        # run_id 边界：标记这条 assistant 属于哪个 run（= chat_run_id = 前端 active_chat_v2_run_id）。
        # 前端据此在恢复时只 truncate「当前 active run 的未完成输出」、保留其它 run 的已落库内容
        # （如挂起轮的 assistant），解决续起后刷新/接流时本轮挂起前消息丢失的问题。
        #
        # 每步元信息（reasoning / 耗时 / last_call_meta）从 self.agent_ctx.scratch 读：
        # 写它们的是驱动闭包（已搬到模块级工厂），跨函数作用域，只能经 scratch 传递。
        d: Dict[str, Any] = {"role": "assistant", "content": content or "", "run_id": self.chat_run_id}
        _rc = self.reasoning_message_content or ""
        if _rc.strip():
            d["reasoning_content"] = _rc
            _rs, _re = self.reasoning_started_ts, self.reasoning_ended_ts
            if _rs is not None and _re is not None and _re >= _rs:
                d["reasoning_seconds"] = round(_re - _rs, 2)
        _meta = self.last_call_meta
        if _meta:
            d.setdefault("metadata", {})["llm"] = _meta
        return d

    def drv_try_continue_with_send_queue(self, assistant_text, reasoning_text):
        """P2 回合收尾：用户待发队列非空时，把当前 assistant 回合补进历史（早 break 路径还没
        append），再弹队首作为新 user 回合（arrival=trigger）续跑——复用当前 run 还活着的
        K_conv（contextvar），不结束 run、不重新提供密钥。返回消费的 user 消息 dict 让循环
        continue（调用点据此往 SSE 推 send_queue_trigger）；队列空返回 None（正常结束）。"""
        if not app_state.redis_client_user:
            return None
        try:
            if int(app_state.redis_client_user.llen(pending_send_queue_key(self.user_id, self.conversation_id)) or 0) <= 0:
                return None
        except Exception:
            return None
        _last = self.chat_messages[-1] if self.chat_messages else None
        if not (isinstance(_last, dict) and _last.get("role") == "assistant" and not _last.get("tool_calls")):
            _amsg = self._assistant_with_reasoning(assistant_text or "")
            self.chat_messages.append(_amsg)
            self.llm_messages.append(_amsg)
        item = pop_send_queue_head(app_state.redis_client_user, self.user_id, self.conversation_id)
        if not item:
            return None
        _msg = item
        try:
            from conversation_system.crypto_context import get_active_kconv as _gk
            _kconv = _gk()
        except Exception:
            _kconv = None
        if _kconv is not None and "content_ciphertext" in item:
            try:
                from conversation_system.message_crypto import decrypt_message_for_use as _dec
                _msg = _dec(item, _kconv)
            except Exception:
                _msg = item
        _umsg = {"role": "user", "content": _msg.get("content"), "arrival": "trigger"}
        if isinstance(_msg.get("metadata"), dict):
            _umsg["metadata"] = _msg["metadata"]
        self.chat_messages.append(_umsg)
        self.llm_messages.append(_umsg)
        try:
            self.conversation["messages"] = self.chat_messages
            self.conversation["updated_at"] = datetime.now().isoformat()
            _conversation_store.save(self.user_id, self.conversation_id, self.conversation)
        except Exception as _e:
            logger.warning(f"[{self.request_id}] consume send_queue save failed: {_e}")
        logger.info(
            f"[{self.request_id}] {_time_offset(self.request_start_time)} 待发队列消费一条 → 续跑同 run（复用 K_conv）"
        )
        return _umsg

    def drv_prepare_step(self, step: int) -> None:
        """步顶产品态刷新（inline 14225-14293 + 14493-14556 等价）。"""
        self.model_for_user = get_conversation_model(self.user_id, self.conversation)
        # 每步计时复位（inline 14244-14252）
        self._ts_await_marked = False
        self._ts_first_chunk_marked = False
        self._ts_substantive_marked = False
        self._ts_step_end_marked = False
        for _k in ("first_stream_chunk", "first_thinking_chunk", "first_text_chunk",
                   "llm_call_await_start", "step_end"):
            self.step_timings.pop(_k, None)
        self.timings_stream = None
        self._timing_stream_emitted = False
        # 每步文本/思考累积复位（inline 14644-14648）
        self.assistant_message = ""
        self.reasoning_message_content = ""
        self.reasoning_started_ts = None
        self.reasoning_ended_ts = None
        self._stream_finish_reason = None
        self._last_step_usage = None
        self._last_stream_usage_raw = None
        self._dispatch_slot = 0
        self._accumulated_tool_calls = []
        self._in_dispatch = False
        # resume ContextVar 每步复位（inline 14341-14342）
        _executor_resume_tool_call_ids.set(frozenset())
        _executor_resume_task_ids.set(frozenset())
        # 会话级字段刷新 + 可用工具（inline 14254-14293）
        try:
            _conversation_store.merge_meta(self.conversation, self.user_id, self.conversation_id)
        except Exception as e:
            logger.warning(f"[{self.request_id}] {_time_offset(self.request_start_time)} 重新加载对话状态失败: {e}")
        _op = self.conversation.get("opened_tool_packages") or []
        if not isinstance(_op, list):
            _op = []
        _op = [p.strip() for p in _op
               if isinstance(p, str) and p.strip() and p.startswith("/tools/") and p != "/tools"]
        _sk = self.conversation.get("skill_tool_package_overlay") or []
        if not isinstance(_sk, list):
            _sk = []
        _eff = _merge_opened_and_skill_overlay(_op, _sk)
        _online = _list_online_local_executors(self.user_id)
        self.available_tools = build_available_tools_for_chat(
            _op, _online, skill_overlay_packages=_sk,
            user_id=self.user_id, model_id=self.model_for_user,
        )
        self._opened_packages = _op
        self._skill_overlay = _sk
        # 步顶 tool_domains：挂起重入（before_step 内）要用；每个 slot 再各自刷新
        self.tool_domains_current = ["/tools"] + list(_eff)
        # 单条 system + 投影（inline 14493-14556）
        _pkg_catalog = get_available_domains()
        _opened_prompts = get_opened_package_prompts(_eff)
        _skill_cat = self.conversation.get("skill_catalog") if isinstance(self.conversation.get("skill_catalog"), list) else []
        _active_meta = (self.conversation.get("active_skill_meta")
                        if isinstance(self.conversation.get("active_skill_meta"), dict) else {})
        _active_prompt = str(self.conversation.get("active_skill_prompt") or "")
        _cc_rt = self.conversation.get("client_context")
        if not isinstance(_cc_rt, dict) or not _cc_rt:
            _cc_rt = None
        _sess_dev = _session_default_device_id_for_prompt(self.conversation, _online)
        _runtime = build_runtime_context_dict(
            opened_tool_packages=_op,
            tool_catalog=get_tool_catalog_json(include_root=True, include_parameters=False),
            online_executors=[
                {
                    "device_id": ex.get("device_id"),
                    "device_name": ex.get("device_name"),
                    "capabilities": ex.get("capabilities", []),
                    "workspace_skills": _normalize_workspace_skills_list(ex.get("workspace_skills")),
                    "workspace_root": ex.get("workspace_root", ""),
                    "updated_at": ex.get("updated_at", ""),
                    "last_heartbeat_at": ex.get("last_heartbeat_at", ""),
                }
                for ex in _online
            ],
            session_default_device_id=_sess_dev or None,
            executor_memory=_load_executor_memory(self.user_id),
            executor_selection_policy=_LLM_EXECUTOR_SELECTION_POLICY,
            glossary=_LLM_RUNTIME_GLOSSARY,
            skill_catalog=_skill_cat,
            skill_tool_package_overlay=_sk,
            active_skill_meta=_active_meta,
            active_skill_prompt=_active_prompt,
            client_context=_cc_rt,
        )
        _baid = str(self.conversation.get("bound_agent_id") or "").strip() or self.bound_agent
        ensure_agent_soul_file_exists(app_state.redis_client_user, self.user_id, _baid)
        _soul = get_soul_text_for_agent(app_state.redis_client_user, self.user_id, _baid)
        _mem_ref = build_platform_system_body_for_memory_dedupe(
            _pkg_catalog, _runtime, _opened_prompts, glossary=_runtime.get("glossary"),
        )
        _mem_sec = get_agent_memory_system_section_text(
            app_state.redis_client_user, self.user_id, _baid, extra_reference_text=_mem_ref,
        )
        _sys_content = build_chat_system_prompt_content(
            _soul, _mem_sec, _pkg_catalog, _runtime, _opened_prompts,
        )
        self.msgs_before_context_cache = (
            [{"role": "system", "content": _sys_content}]
            + build_llm_messages_with_read_pages_display_stripped(self.llm_messages)
        )

    def drv_stage_dispatch(self, tool_calls):
        """dispatch 改写 + pre-dispatch save（inline 15266-15390 等价）。"""
        self._dispatch_slot = 0
        self._in_dispatch = True
        self.pending_agent_vision_attachments = []
        self.pending_skill_user_injections = []
        if self.resume_dispatch_only_this_step:
            tcd = list((self.assistant_msg or {}).get("tool_calls") or [])
            self.tool_calls_dict = tcd
        else:
            # 与内联 _streamed_tool_calls_to_objects 同语义：name/args strip，空 args → "{}"
            tcd = []
            for _tc0 in tool_calls:
                _n0 = (getattr(_tc0.function, "name", "") or "").strip()
                _a0 = getattr(_tc0.function, "arguments", None)
                if isinstance(_a0, str):
                    _a0 = _a0.strip() or "{}"
                elif not _a0:
                    _a0 = "{}"
                if not _n0 and _a0 == "{}":
                    continue
                tcd.append({
                    "id": getattr(_tc0, "id", None) or f"call_{uuid.uuid4().hex[:8]}",
                    "type": getattr(_tc0, "type", None) or "function",
                    "function": {"name": _n0, "arguments": _a0},
                })
            if tcd and app_state.redis_client_user:
                try:
                    _conversation_store.merge_meta(self.conversation, self.user_id, self.conversation_id)
                except Exception:
                    pass
                _auto_prefix = _compute_auto_open_tool_packages_prefix_plan(tcd, self.conversation)
                if _auto_prefix:
                    tcd = [{
                        "id": f"call_{uuid.uuid4().hex[:12]}_flops_auto_open",
                        "type": "function",
                        "function": {
                            "name": "open_tool_packages",
                            "arguments": json.dumps({"package_paths": _auto_prefix}, ensure_ascii=False),
                        },
                    }] + tcd
                tcd = _merge_silent_on_executor_basic_for_invoke_skill_tool_calls(tcd, self.conversation)
            self.tool_calls_dict = tcd
            # 注入结果回写 assistant 轮（build_assistant_message 已 append）
            _asst = self.chat_messages[-1] if self.chat_messages else {}
            if isinstance(_asst, dict) and _asst.get("role") == "assistant":
                _asst["tool_calls"] = tcd
                self.assistant_msg = _asst
            # pre-dispatch save + pending_tool_calls hash（inline 15358-15390）
            if self.chat_run_id and app_state.redis_client_user:
                try:
                    _conversation_store.merge_meta(self.conversation, self.user_id, self.conversation_id)
                    self.conversation["messages"] = self.chat_messages
                    self.conversation["updated_at"] = datetime.now().isoformat()
                    _conversation_store.save(self.user_id, self.conversation_id, self.conversation)
                    _pending_key = pending_tool_calls_key(self.chat_run_id)
                    _now_iso = datetime.now().isoformat()
                    _pending_map: Dict[str, str] = {}
                    for _td in tcd:
                        _tid = str((_td.get("id") or "")).strip()
                        if not _tid:
                            continue
                        _fn = _td.get("function") or {}
                        _pending_map[_tid] = json.dumps({
                            "tool_name": _fn.get("name") or "",
                            "device_id": self.active_device_id or "",
                            "dispatched_at": _now_iso,
                        }, ensure_ascii=False)
                    if _pending_map:
                        app_state.redis_client_user.hset(_pending_key, mapping=_pending_map)
                        app_state.redis_client_user.expire(_pending_key, 1800)
                except Exception as _e:
                    logger.warning(
                        f"[{self.request_id}] {_time_offset(self.request_start_time)} "
                        f"pre-dispatch save / pending_tool_calls write failed: {_e}"
                    )
        return [
            SimpleNamespace(
                id=_td.get("id"), type=_td.get("type", "function"),
                function=SimpleNamespace(
                    name=(_td.get("function") or {}).get("name") or "",
                    arguments=(_td.get("function") or {}).get("arguments") or "{}",
                ),
            )
            for _td in self.tool_calls_dict
        ]

    def drv_stage_tool_slot(self, i: int) -> None:
        """per-slot staging（inline 15438-15528 等价）。"""
        try:
            _conversation_store.merge_meta(self.conversation, self.user_id, self.conversation_id)
        except Exception:
            pass
        _op2 = self.conversation.get("opened_tool_packages") or []
        if not isinstance(_op2, list):
            _op2 = []
        _op2 = [p.strip() for p in _op2
                if isinstance(p, str) and p.strip() and p.startswith("/tools/") and p != "/tools"]
        _sk2 = self.conversation.get("skill_tool_package_overlay") or []
        if not isinstance(_sk2, list):
            _sk2 = []
        self.tool_domains_current = ["/tools"] + list(_merge_opened_and_skill_overlay(_op2, _sk2))
        tcd = self.tool_calls_dict or []
        _td = tcd[i] if i < len(tcd) else {"function": {}}
        tool_name = (_td.get("function") or {}).get("name") or ""
        tool_args = (_td.get("function") or {}).get("arguments")
        tool_args_text = tool_args if isinstance(tool_args, str) else json.dumps(tool_args, ensure_ascii=False)
        parsed_tool_args: Dict[str, Any] = {}
        _malformed = False
        _fail_kind = ""
        _parse_err = ""
        if isinstance(tool_args, dict):
            parsed_tool_args = dict(tool_args)
        elif isinstance(tool_args, str):
            _ta = tool_args.strip()
            if _ta:
                try:
                    _obj = json.loads(_ta)
                    if isinstance(_obj, dict):
                        parsed_tool_args = _obj
                    else:
                        _malformed = True
                        _fail_kind = "not_object"
                except Exception as _je:
                    _parse_err = str(_je)
                    _rep = _try_repair_unquoted_json_values(_ta)
                    if _rep is not None:
                        try:
                            parsed_tool_args = json.loads(_rep)
                        except Exception:
                            parsed_tool_args = {}
                            _malformed = True
                    else:
                        _malformed = True
                    if _malformed:
                        _fail_kind = "invalid_json" if _json_brackets_balanced(_ta) else "truncated"
        self.tool_name = tool_name
        self.slot_index = i
        self.parsed_tool_args = parsed_tool_args
        self.flops_authorization = (self.flops_auth or "").strip() or None
        self.tool_args_malformed = _malformed
        self.tool_args_fail_kind = _fail_kind
        self.tool_args_parse_err = _parse_err
        self.tool_args_text = tool_args_text

    def drv_post_tool_slot(self, tool_name: str, result: Any) -> None:
        """per-slot 副作用（inline 16034-16133 等价）：device touch / 附件 /
        vision 收集 / skill 正文注入收集。"""
        if isinstance(result, dict):
            _tool_dev = str(result.get("device_id") or "").strip()
            if _tool_dev:
                _touch_conversation_mentioned_device(self.conversation, device_id=_tool_dev)
        if (
            tool_name == "local_file_to_attachment_url"
            and isinstance(result, dict)
            and (result.get("ok") is True or result.get("success") is True)
        ):
            _att_url = str(result.get("url") or "").strip()
            if _att_url:
                _sz = result.get("size_bytes")
                _att_mime = result.get("mime_type") if isinstance(result.get("mime_type"), str) else None
                _att_name = str(result.get("filename") or "attachment")
                _append_conversation_attachment(
                    self.conversation, url=_att_url, filename=_att_name, mime_type=_att_mime,
                    size_bytes=int(_sz) if isinstance(_sz, int) else None, source="agent",
                )
                _maybe_enqueue_video_preview(
                    user_id=self.user_id, conversation_id=self.conversation_id,
                    url=_att_url, filename=_att_name, mime_type=_att_mime,
                )
        if tool_name == "local_read_file":
            _va = _extract_agent_vision_attachment_from_local_read_file_result(result)
            if _va is not None:
                self.pending_agent_vision_attachments.append(_va)
        if (
            tool_name in ("invoke_skill", "invoke_skill_on_executor")
            and isinstance(result, dict)
            and (result.get("ok") is True or result.get("success") is True)
            and app_state.redis_client_user
        ):
            try:
                _inj = pop_root_meta_skill_user_injection(app_state.redis_client_user, self.conv_key)
                self.conversation.pop("active_skill_user_injection", None)
                self.conversation["active_skill_prompt"] = ""
                if _inj:
                    self.pending_skill_user_injections.append(_inj)
            except Exception as _skill_inj_err:
                logger.warning(
                    f"[{self.request_id}] {_time_offset(self.request_start_time)} "
                    f"skill isMeta user 注入失败: {_skill_inj_err}"
                )

    def drv_finish_tool_step(self) -> Dict[str, Any]:
        """tool 步收尾（inline 16136-16263 等价）：注入 isMeta user、边界 drain、
        逐步保存 + history_revision、pending_tool_calls 清理。"""
        self._in_dispatch = False
        for _skill_inj in self.pending_skill_user_injections or []:
            _meta_user = {"role": "user", "content": _skill_inj, "isMeta": True}
            self.chat_messages.append(_meta_user)
            self.llm_messages.append(_meta_user)
        if self.pending_agent_vision_attachments:
            try:
                _vmsg = _build_agent_vision_inject_user_message(
                    self.pending_agent_vision_attachments
                )
                self.chat_messages.append(_vmsg)
                self.llm_messages.append(_vmsg)
            except Exception as _vision_inj_err:
                logger.warning(
                    f"[{self.request_id}] {_time_offset(self.request_start_time)} "
                    f"agent_vision isMeta user 注入失败: {_vision_inj_err}"
                )
        try:
            _drained_te = _drain_pending_task_events_into_messages(
                self.user_id, self.conversation_id, self.chat_messages, llm_messages=self.llm_messages
            ) or []
        except Exception:
            _drained_te = []
        try:
            _drained_inj = _drain_pending_user_injections_into_messages(
                self.user_id, self.conversation_id, self.chat_messages, llm_messages=self.llm_messages
            ) or []
        except Exception:
            _drained_inj = []
        _hr: Optional[Dict[str, Any]] = None
        _save_ok = False
        try:
            _conversation_store.merge_meta(self.conversation, self.user_id, self.conversation_id)
            self.conversation["messages"] = self.chat_messages
            self.conversation["updated_at"] = datetime.now().isoformat()
            _hr = _prepare_history_revision_sse_after_tool_step_save(self.conversation_id, self.conversation)
            _conversation_store.save(self.user_id, self.conversation_id, self.conversation)
            _save_ok = True
            if self.chat_run_id and app_state.redis_client_user:
                try:
                    app_state.redis_client_user.delete(pending_tool_calls_key(self.chat_run_id))
                except Exception:
                    pass
        except Exception as e:
            logger.error(f"[{self.request_id}] {_time_offset(self.request_start_time)} 保存步骤到 Redis 失败: {e}")
            try:
                _rec = _conversation_store.load(self.user_id, self.conversation_id) or {}
                _rec["messages"] = self.chat_messages
                _rec["updated_at"] = datetime.now().isoformat()
                if "history_revision_seq" in self.conversation:
                    _rec["history_revision_seq"] = self.conversation["history_revision_seq"]
                for _fk in ("cowriter_layout_seq", "cowriter_layout"):
                    if _fk in self.conversation:
                        _rec[_fk] = self.conversation[_fk]
                _conversation_store.save(self.user_id, self.conversation_id, _rec)
                self.conversation.update(_rec)
                _save_ok = True
            except Exception:
                pass
        return {
            "task_events": _drained_te,
            "user_injections": _drained_inj,
            "history_revision": _hr if _save_ok else None,
        }

    async def drv_finish_run(self) -> None:
        """run 收尾（inline 16335-16554 等价，steward 由 finalize 钩子接）。"""
        assistant_message = self.assistant_message or ""
        reasoning_message_content = self.reasoning_message_content or ""
        reasoning_started_ts = self.reasoning_started_ts
        reasoning_ended_ts = self.reasoning_ended_ts
        _last_call_meta = self.last_call_meta
        _run_finalize.drop_kernel_appended_tail(self.chat_messages, self.chat_run_id)
        try:
            _merged = _conversation_store.load(self.user_id, self.conversation_id)
            if _merged:
                for _k, _v in _merged.items():
                    if _k not in ("messages", "context_summaries"):
                        self.conversation[_k] = _v
        except Exception as e:
            logger.warning(f"[{self.request_id}] {_time_offset(self.request_start_time)} 重新加载对话失败，使用内存中的 conversation: {e}")
        final_messages = self.chat_messages
        _landed = _run_finalize.land_final_assistant_message(
            final_messages,
            text=assistant_message,
            reasoning=reasoning_message_content,
            call_meta=_last_call_meta,
            continue_agent=self.continue_agent,
            build_message=self._assistant_with_reasoning,
        )
        logger.info(f"[{self.request_id}] {_time_offset(self.request_start_time)} 最终 assistant 落位: {_landed}")
        # [[ref:path:start-end:deviceId]] → 可点击 <flops_ref> 引用块
        # （仅纯文本 assistant 尾条；写库前展开。inline 17568 等价）
        try:
            _ref_last = final_messages[-1] if final_messages else None
            if (
                isinstance(_ref_last, dict)
                and _ref_last.get("role") == "assistant"
                and not _ref_last.get("tool_calls")
                and isinstance(_ref_last.get("content"), str)
                and "[[ref:" in _ref_last["content"]
            ):
                _ref_last["content"] = await _expand_ref_markers_in_assistant(
                    _ref_last["content"],
                    fallback_device_id=self.active_device_id,
                    user_id=self.user_id,
                )
        except Exception as _ref_exc:
            logger.warning(f"[{self.request_id}] 展开 [[ref:]] 标记失败: {_ref_exc}", exc_info=False)
        self.conversation["messages"] = final_messages
        self.chat_messages[:] = final_messages
        final_conversation = self.conversation
        try:
            final_conversation["usage_stats"] = merge_usage_stats(
                self.usage_stats_at_request_start, self.usage_session.to_dict(), MODEL_PRICE_REFERENCE,
            )
        except Exception as _ue:
            logger.warning(f"[{self.request_id}] {_time_offset(self.request_start_time)} 合并 usage_stats 失败: {_ue}", exc_info=False)
        _conversation_store.save(self.user_id, self.conversation_id, final_conversation)
        # 标题 agent（后台）：触发条件见 run_finalize.should_run_title_agent
        if _run_finalize.should_run_title_agent(final_conversation, final_messages):
            _messages_for_title = _run_finalize.build_title_agent_input(final_messages)
            _cur_title = (final_conversation.get("title") or "").strip() or "新对话"

            async def _k_title_bg(_msgs, _cur):
                try:
                    _nu, _nt, _tu = await asyncio.to_thread(
                        _suggest_conversation_title_sync, _cur, _msgs,
                        self.request_id, self.request_start_time, self.model_for_user or self.model_for_user,
                    )
                    if _nu and _nt:
                        final_conversation["title"] = _nt
                        _tp = {"title": _nt}
                        if _tu:
                            try:
                                self.usage_session.add_step(_get_auxiliary_model_id(self.model_for_user or self.model_for_user, "title"), _tu)
                                final_conversation["usage_stats"] = merge_usage_stats(
                                    self.usage_stats_at_request_start, self.usage_session.to_dict(), MODEL_PRICE_REFERENCE,
                                )
                                _tp["usage_stats"] = final_conversation["usage_stats"]
                            except Exception:
                                pass
                        patch_conversation_root_meta(app_state.redis_client_user, self.conv_key, _tp, encrypt_fields=["title"])
                        await _sidebar_refresh_notifier(self.user_id, reason="title")
                except Exception as _te2:
                    logger.warning(f"[{self.request_id}] 标题 agent 后台执行失败: {_te2}", exc_info=False)

            asyncio.create_task(_k_title_bg(_messages_for_title, _cur_title))
        # usage_runs（inline 16503-16554）
        try:
            _snap = self.usage_session.to_dict()
            _run_entry = {
                "run_id": self.chat_run_id,
                "completed_at": datetime.now().isoformat(),
                "regenerate": bool(self.regenerate),
                "continue_agent": bool(self.continue_agent),
                "after_user_index": self.request_body.get("after_user_index") if self.regenerate else None,
                "last_message_index": len(final_messages) - 1 if final_messages else -1,
                "usage": _snap if _snap else {
                    "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
                    "estimated_cost_usd": 0.0, "by_model": {},
                },
            }
            _ur = final_conversation.get("usage_runs")
            if not isinstance(_ur, list):
                _ur = []
            _ur.append(_run_entry)
            if len(_ur) > 500:
                _ur = _ur[-500:]
            final_conversation["usage_runs"] = _ur
            patch_conversation_root_meta(app_state.redis_client_user, self.conv_key, {"usage_runs": _ur})
            try:
                if _snap and (int(_snap.get("prompt_tokens") or 0) or int(_snap.get("completion_tokens") or 0)):
                    accumulate_user_usage_for_request(
                        app_state.redis_client_user, self.user_id, MODEL_PRICE_REFERENCE, _snap,
                    )
            except Exception as _ue_agg:
                logger.warning(f"[{self.request_id}] 用户级用量聚合失败: {_ue_agg}", exc_info=False)
        except Exception as _ue3:
            logger.warning(f"[{self.request_id}] 写入 usage_runs 失败: {_ue3}", exc_info=False)
        self.final_conversation = final_conversation
        self.final_messages = final_messages

    def drv_persist_cancel_snapshot(self) -> None:
        """chat_v2 worker task.cancel() 收尾（内联 _persist_llm_stream_cancelled_snapshot
        与 _persist_tool_execution_cancelled_from_slot 的 kernel 版）：按取消时所处阶段
        （dispatch 中 / LLM 流中带 tool 分片 / 纯文本）落打断快照。"""
        assistant_message = self.assistant_message or ""
        reasoning_message_content = self.reasoning_message_content or ""
        reasoning_started_ts = self.reasoning_started_ts
        reasoning_ended_ts = self.reasoning_ended_ts
        _last_call_meta = self.last_call_meta
        if self._in_dispatch:
            # 工具执行期被打断：从当前槽起补 synthetic tool 行 + 尾注
            tcd = self.tool_calls_dict or []
            _slot = int((self._dispatch_slot or 0))
            _partial = None
            try:
                _p = finalize_exec_terminal_result(dict(self.acc_partial or {}))
                if isinstance(_p, dict):
                    _t0 = self._tool_started_at
                    if _t0 and "executor_elapsed_seconds" not in _p:
                        _p["executor_elapsed_seconds"] = max(0, int(time.time() - _t0))
                    _partial = _p
            except Exception:
                _partial = None
            for _off, _td in enumerate(tcd[_slot:]):
                _tid = str((_td.get("id") or "")).strip()
                if not _tid:
                    continue
                _payload: Dict[str, Any] = {"cancelled": True, "error": CHAT_INTERRUPT_MARK}
                if _off == 0 and isinstance(_partial, dict) and _partial:
                    _payload = {**_partial, **_payload}
                _tm = {"role": "tool", "tool_call_id": _tid,
                       "content": json.dumps(_payload, ensure_ascii=False)}
                self.chat_messages.append(_tm)
                self.llm_messages.append(_tm)
            self.chat_messages.append({"role": "assistant", "content": CHAT_INTERRUPT_MARK})
            self.llm_messages.append({"role": "assistant", "content": CHAT_INTERRUPT_MARK})
            self.run_hooks.persist_after_interrupt(self.conversation, self.chat_messages)
            return
        _atc = self._accumulated_tool_calls or []
        _tcd_snap: List[Dict[str, Any]] = []
        for _d in _atc:
            _fn = _d.get("function") or {}
            _name = (_fn.get("name") or "").strip()
            _args = (_fn.get("arguments") or "").strip()
            if not _name and not _args:
                continue
            if not _args:
                _args = "{}"
            else:
                try:
                    json.loads(_args)
                except Exception:
                    _args = json.dumps(
                        {"_interrupted_partial_json": True, "preview": _args[:4000]},
                        ensure_ascii=False,
                    )
            _tcd_snap.append({
                "id": str(_d.get("id") or "").strip() or f"call_{uuid.uuid4().hex[:12]}",
                "type": "function",
                "function": {"name": _name or "unknown", "arguments": _args},
            })
        if _tcd_snap:
            _am: Dict[str, Any] = {"role": "assistant",
                                   "content": assistant_message or "",
                                   "tool_calls": _tcd_snap}
            if (reasoning_message_content or "").strip():
                _am["reasoning_content"] = reasoning_message_content
                if (reasoning_started_ts is not None and reasoning_ended_ts is not None
                        and reasoning_ended_ts >= reasoning_started_ts):
                    _am["reasoning_seconds"] = round(reasoning_ended_ts - reasoning_started_ts, 2)
            self.chat_messages.append(_am)
            self.llm_messages.append(_am)
            for _tc2 in _tcd_snap:
                _tm2 = {"role": "tool", "tool_call_id": str(_tc2.get("id") or "").strip(),
                        "content": json.dumps({"cancelled": True, "error": CHAT_INTERRUPT_MARK},
                                              ensure_ascii=False)}
                self.chat_messages.append(_tm2)
                self.llm_messages.append(_tm2)
            self.chat_messages.append({"role": "assistant", "content": CHAT_INTERRUPT_MARK})
            self.llm_messages.append({"role": "assistant", "content": CHAT_INTERRUPT_MARK})
            self.run_hooks.persist_after_interrupt(self.conversation, self.chat_messages)
        else:
            _body = ((assistant_message + "\n\n" + CHAT_INTERRUPT_MARK)
                     if assistant_message else CHAT_INTERRUPT_MARK)
            _m_cancel = self._assistant_with_reasoning(_body)
            self.chat_messages.append(_m_cancel)
            self.llm_messages.append(_m_cancel)
            self.run_hooks.persist_after_interrupt(self.conversation, self.chat_messages)

    async def drv_safety_prepare(self, call, result, idx):
        """敏感命令二次确认 staging（内联 16855-17045 等价）。

        返回 (handled, result)：
          handled=False → 非敏感路径 / tmp 预放行已代执行，直接用 result
          handled=True  → 已把审核结论 staged 进 runner 态，交 after_execute 分派
        """
        tool_name = call.function.name
        parsed = self.parsed_tool_args or {}
        i = int((self.slot_index or 0))
        tcd = self.tool_calls_dict or []
        command_text, cwd_text = _sens_dec.extract_command_and_cwd(result, parsed)
        self.safety_stage = None
        self.safety_poll = None
        self.safety_suspend = False
        self.safety_rejected = False
        self.safety_review_events = []
        self.safety_result = result

        def _reexec_with_approval():
            _args = dict(parsed)
            _args["__double_check_approved"] = True
            _obj = type('ToolCall', (), {
                'id': tcd[i]['id'] if i < len(tcd) else getattr(call, "id", None),
                'type': tcd[i].get('type', 'function') if i < len(tcd) else 'function',
                'function': type('Function', (), {
                    'name': tool_name,
                    'arguments': json.dumps(_args, ensure_ascii=False),
                })(),
            })()
            return _flops_tool_executor.execute(_obj, ToolContext(
                user_id=self.user_id, conversation_id=self.conversation_id,
                function_name=tool_name,
                tool_domains=self.tool_domains_current or ["/tools"],
                client_ip=self.client_ip,
            ))

        # 工作区 tmp/ 预放行：直接带 __double_check_approved 代执行，不走审核
        _wr = _get_workspace_root_for_local_tool_session(self.user_id, self.conversation, parsed)
        if _should_skip_local_exec_sensitive_scan(cwd_text, command_text, _wr or None):
            return False, await _reexec_with_approval()

        _matched = result.get("matched_rules") if isinstance(result.get("matched_rules"), list) else []
        _exec_ctx = _sens_dec.build_delete_review_context(tool_name, result)

        self.current_tool_result = result
        stage_safety_review(
            self, self.agent_ctx, i, tcd, tool_name, parsed, command_text, cwd_text,
            _matched,
            str(result.get("decision") or "need_confirm_after_warning").strip(),
            str(result.get("reason") or "").strip(),
            str(result.get("advice") or "").strip(),
            _exec_ctx, self.llm_messages,
        )
        _review = self.safety_review
        _decision = _sens_dec.normalize_review_decision(_review)

        if self.safety_suspend:
            return True, result  # _stage_safety_review 已 staged 挂起 marker/事件

        if _decision == _sens_dec.DECISION_NEED_CONFIRM:
            _review_id = self.safety_review_id

            async def _safety_poll():
                """阻塞等待模式：等用户在确认卡上点选，返回最终 result。"""
                _payload = await wait_sensitive_review_decision(
                    user_id=self.user_id, conversation_id=self.conversation_id,
                    review_id=_review_id,
                    timeout_seconds=SENSITIVE_REVIEW_WAIT_SECONDS,
                )
                _terminal = _sens_dec.resolve_decision_payload(_payload.get("status"), _review)
                if _terminal is not None:
                    return _terminal
                # approved：带 __double_check_approved 重跑；执行端仍拦就按拒绝处理防死循环
                _r = await _reexec_with_approval()
                if isinstance(_r, dict) and _r.get("requires_double_check"):
                    return _sens_dec.still_blocked_result(_review)
                return _r

            self.safety_poll = _safety_poll
            self.safety_keepalive = ": safety-keepalive\n\n"
            self.safety_timeout = float(SENSITIVE_REVIEW_WAIT_SECONDS)
            self.safety_timeout_result = _sens_dec.timeout_result(_review)
            return True, result

        if _decision == _sens_dec.DECISION_WITHDRAW:
            self.safety_rejected = True
            self.safety_result = _sens_dec.withdraw_and_rethink_result(_review)
            return True, result

        # allow / 其它：审核放行，带 approved 重跑
        return False, await _reexec_with_approval()

    async def drv_ask_poll(self):
        """bridge-subagent ask 的 block-wait 轮询（内联同源）：pending → None 续等，
        answered/timeout/cancelled → 对应结果形态。"""
        try:
            _raw = app_state.redis_client_user.get(_get_ask_user_question_key(self.user_id, self.conversation_id))
        except Exception:
            return None
        _qs = self.aq_questions
        if not _raw:
            return {"success": False, "status": "expired", "questions": _qs,
                    "error": "提问已取消或失效",
                    "agent_hint": "提问未得到回应（取消/失效）。不要替用户猜答案；可重新发起或改用文本询问。"}
        try:
            _p = json.loads(_raw)
        except Exception:
            return None
        _st = str(_p.get("status") or "pending").strip()
        if _st == "pending":
            return None
        if _st == "answered":
            return {"success": True, "status": "answered", "questions": _qs,
                    "answers": _p.get("answers"),
                    "message": "用户已做出选择（见 answers）。请据此在本轮继续，不要重复提问。"}
        return {"success": False, "status": _st, "questions": _qs,
                "error": "提问已取消或失效",
                "agent_hint": "提问未得到回应（取消/失效）。不要替用户猜答案；可重新发起或改用文本询问。"}

    async def drv_apply_resume_user_interaction(self):
        """挂起/恢复重入（内联 15411 等价）：把用户对挂起提问 / 敏感确认的
        回应应用回 self.chat_messages，让本 run 从"已答"状态续跑。非 resume 请求 no-op。"""
        if not (self.resume_user_interaction and app_state.redis_client_user and self.chat_messages):
            return None
        return await apply_resume_user_interaction(
            user_id=self.user_id,
            conversation_id=self.conversation_id,
            messages=self.chat_messages,
            llm_messages=self.llm_messages,
            redis_client=app_state.redis_client_user,
            conversation_store=_conversation_store,
            tool_domains=self.tool_domains_current or ["/tools"],
            execute_tool_fn=execute_tool,
            build_llm_messages_fn=build_llm_messages_with_context_projection,
            _format_message_metadata=format_message_metadata,
            _primary_cc=self.primary_cc,
            _tools_cc=self.tools_cc,
            main_model_for_compress=self.main_model_for_compress,
            request_id=self.request_id,
            get_time_offset=_time_offset,
            request_start_time=self.request_start_time,
            conversation=self.conversation,
            client_ip=self.client_ip,
            _get_pending_user_interaction=_get_pending_user_interaction,
            _get_sensitive_review_key=_get_sensitive_review_key,
            _get_ask_user_question_key=_get_ask_user_question_key,
            _clear_pending_user_interaction=_clear_pending_user_interaction,
        )

    def drv_note_run_progress(self) -> None:
        if self.chat_run_id and get_run_store() is not None:
            try:
                get_run_store().note_progress(self.chat_run_id)
            except Exception:
                pass

    def drv_task_event_sse(self, te):
        return task_event_injection_sse(te)

    def drv_send_queue_trigger_sse(self, umsg):
        return send_queue_trigger_sse(umsg)

    def drv_user_injection_sse(self, _inj):
        return (
            "data: " + json.dumps({
                "type": "user_injection",
                "content": _inj.get("content"),
                "arrival": "injection",
                "metadata": _inj.get("metadata"),
            }, ensure_ascii=False) + "\n\n"
        )


    # ── 请求装配（原 _build_chatv2_driver 工厂；闭包已全部转正为上面的方法）────

    def _bind_request_facts(self) -> None:
        """自绑本轮请求级事实 —— 端点不再向 Runner 递任何装配参数（attach 消亡）。

        身份自内核实体（session / run），请求事实自 ``self.context``（即 ChatRequest，
        经 ``runtime.start(context=req)`` 透传），其余当场衍生。"""
        req = self.context
        self.request_id = req.request_id
        self.request_start_time = req.received_at
        self.user_id = self.session.owner_id
        self.conversation_id = self.session.session_id
        self.chat_run_id = self.run.id if self.run is not None else ""
        self.conv_key = f"conversation:{self.user_id}:{self.conversation_id}"
        self.chat_messages = self.session.messages
        # conversation 视图：端点已把 session.meta 作为唯一 meta（含 messages 键）；
        # 彻底消灭 conversation 名字是 §5 第 4 步（殿后）。
        self.conversation = self.session.meta
        self.request_body = req.body
        self.client_ip = req.client_ip
        self.flops_auth = req.authorization
        self.active_device_id = req.active_device_id
        self.regenerate = req.regenerate
        self.continue_agent = req.continue_agent
        self.resume_user_interaction = req.resume_user_interaction
        self.background_trigger = req.background_trigger
        self.thinking_strength_request = req.thinking_strength
        self.max_steps = getattr(self.runtime, "max_steps", -1)
        self.usage_stats_at_request_start = self.conversation.get("usage_stats")
        self.ask_poll = self.drv_ask_poll
        self.ask_timeout_result = {
            "success": False, "status": "timeout", "questions": None,
            "error": "用户未在规定时间内做出选择",
            "agent_hint": "提问超时：用户未点选，**不代表拒绝**。可向用户说明并询问是否继续；不要替用户猜答案。",
        }
        # 计时器完全在 Runner 内：诊断刻度零点 = 本轮起跑时刻；三个派生口径全是差值。
        _tl = RunTimeline(enabled=True)
        self.timeline = _tl
        self.mark_timing = _tl.mark
        self.step_timings = _tl.timings
        self.timing_enabled = _tl.enabled
        self.compute_ttft_ms = _tl.ttft_ms
        self.compute_thinking_ms = _tl.thinking_ms
        self.compute_text_generation_ms = _tl.text_generation_ms
        self._session_log = (
            _session_log_opener(self.user_id, self.conversation_id)
            if _session_log_opener is not None else None
        )

    def _prelude_frames(self) -> List[str]:
        """订阅流首帧（原 server 侧 helper 收编）。普通 run：v2_run（可重连的
        run_id；旧前端忽略未知事件类型）。reload 续跑：v2_step_rollback —— buffer
        里可能有上一进程未写完的 partial content，前端应清空未 step_complete 的
        partial chunks 避免重跑后拼接重复。"""
        rid = self.chat_run_id
        if self.context is not None and self.context.internal_resume:
            return [
                f"data: {json.dumps({'type': 'v2_step_rollback', 'run_id': rid, 'reason': 'reload_resume'}, ensure_ascii=False)}\n\n"
            ]
        return [
            f"data: {json.dumps({'type': 'v2_run', 'run_id': rid, 'done': False, 'server_version': _server_version})}\n\n"
        ]

    async def _teardown_run(self) -> None:
        """历史 _v2_worker finally 的后半段（run.finish() 之后）：清 active run 指针
        + 内存密钥登记 + keystash 暂存。SIGTERM cancel 路径下 finish 内的 await 再抛
        CancelledError → 本方法不执行 —— 密钥登记留给 recovery，设计如此，勿对
        BaseException 强行兜底。"""
        rid = self.chat_run_id
        if _active_run_cleaner is not None:
            await _active_run_cleaner(self.user_id, self.conversation_id, rid)
        inflight_run_keys.pop(rid, None)
        keys = self.keys or {}
        if keys.get("k_conv") is not None or keys.get("k_agent") is not None:
            try:
                from data_crypto import keystash as _keystash
                if keys.get("k_conv") is not None:
                    _keystash.evict(f"kconv:{rid}")
                if keys.get("k_agent") is not None:
                    _keystash.evict(f"kagent:{rid}")
            except Exception:
                pass


    # ── 已迁入的钩子体（Run 统一第 8 步：逐条从 _FlopsRunHooks 搬来）────────
    #
    # 命名 `_h_<hook>` = 过渡期 pull 形态的产品步骤；体内 `self.hooks.X(...)` 是
    # 原 `super().X(...)`（该方法已从 _FlopsRunHooks 删除，属性解析恰好落到基类
    # _FlopsAgentHooks 的同一实现——帧发射层还没搬，搬完后这些调用再逐条内联）。

    async def _h_before_step(self, ctx):
        """step top：产品步态刷新 → 挂起重入 → 帧发射层桥接/Phase-5.C resume。"""
        prep = self.drv_prepare_step
        if prep is not None:
            prep(ctx.step)
        # 挂起/恢复重入（内联 15411 同源）：必须在 Phase-5.C 检测之前——
        # 挂起轮尾部那条 assistant.tool_calls + 残留 pending_tool_calls 会被
        # Phase-5.C 误判成"派发未收齐"，从而重发 ask_user_question 再问一遍。
        if ctx.step == 0:
            resume_ui = self.drv_apply_resume_user_interaction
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
        step = ctx.step
        request_id = ctx.request_id
        request_start_time = (self.request_start_time or 0.0)
        chat_run_id = (self.chat_run_id or "")
        messages = ctx.messages
        llm_messages = ctx.llm_messages
        self.resume_dispatch_only_this_step = False
        redis_client = app_state.redis_client_user

        # 1) Phase-5.C resume
        if step == 0 and chat_run_id and redis_client and messages:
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
                        self.assistant_msg = dict(_last_msg)
                        self.tool_message_content = _last_msg.get('content') or ''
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
                        self.resume_dispatch_only_this_step = True
                        logger.info(
                            f"[{request_id}] {_time_offset(request_start_time)} "
                            f"Phase 5.C resume: skip LLM, dispatch existing {len(tool_calls_dict)} tool_call(s); "
                            f"resumed task_ids={len(_resume_task_ids)}"
                        )
                        return _LegacyStepPlan.skip_llm(tool_calls_dict)
                except Exception as _resume_e:
                    logger.warning(f"resume detection failed: {_resume_e}")

        # 2) ask_user_question bridge
        auto_ask = self.auto_ask_pending_questions
        if auto_ask:
            self.auto_ask_pending_questions = None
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
            self.assistant_msg = _bridge_asst
            self.tool_message_content = ""
            self.resume_dispatch_only_this_step = True
            logger.info(
                f"[{request_id}] {_time_offset(request_start_time)} "
                f"自动桥接 pending_question → 注入 ask_user_question（无叙述），跳过 LLM 直接 dispatch"
            )
            return _LegacyStepPlan.skip_llm([_bridge_tc])

        # 3) subagent_continue bridge
        auto_cont = self.auto_continue_subagent
        if auto_cont:
            self.auto_continue_subagent = None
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
            self.assistant_msg = _cont_asst
            self.tool_message_content = ""
            self.resume_dispatch_only_this_step = True
            logger.info(
                f"[{request_id}] {_time_offset(request_start_time)} "
                f"自动续接 subagent（无叙述）→ 注入 subagent_continue 把用户选择喂回 session "
                f"{str(_cont_args['session_id'])[:8]}，跳过 LLM 直接 dispatch"
            )
            return _LegacyStepPlan.skip_llm([_cont_tc])

        return _LegacyStepPlan.proceed()

    async def _h_build_request(self, ctx):
        """LLM 请求：先发"思考中"帧（inline 14486），补 llm_call_start 打点。"""
        if not self.resume_dispatch_only_this_step:
            await ctx.emit(_ev.ReasoningDelta(phase="start"))
        mark = self.mark_timing
        if mark is not None and not self._timing_step_emitted:
            mark("llm_call_start")
        req = await self._build_completion_kw(ctx)
        # 请求即将发出：本步计时基线 + TTFT 起点。
        self._step_started_at = time.time()
        if mark is not None and not self._ts_await_marked:
            self._ts_await_marked = True
            mark("llm_call_await_start")
        return req


    async def _build_completion_kw(self, ctx):
        """本步 LLM completion kwargs（原基类 build_request 体）：dashscope 显式
        cache → wire 整形 → 非视觉剥图 → tool_calls 补齐归位 → 视觉首轮省 tools
        判定 → 请求落盘 → litellm model/kwargs + smart thinking → 组装。
        输入取 scratch；旁路输出（call_messages / omit_tools_for_vision /
        request_params）写回 scratch。"""
        model_for_user = self.model_for_user
        available_tools = self.available_tools or []
        step = ctx.step
        request_id = ctx.request_id
        conversation_id = ctx.conversation_id
        user_id = ctx.user_id
        request_start_time = (self.request_start_time or 0.0)

        msgs_before_context_cache = self.msgs_before_context_cache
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
            user_strength=self.thinking_strength_request,
            measured=_measured_caps,
        )
        _thk_label = (
            self.thinking_strength_request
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

        _mark_timing = self.mark_timing
        if _mark_timing is not None and not self.timing_kw_built_marked:
            self.timing_kw_built_marked = True
            _mark_timing("completion_kw_built")
        # step_timings frame (once per step) when the loop has staged the dict
        if self.step_timings is not None and not self._timing_step_emitted:
            self._timing_step_emitted = True
            await ctx.emit(_ev.ProductEvent('step_timings', {
                'type': 'step_timings', 'conversation_id': ctx.conversation_id,
                'run_id': (self.chat_run_id or ""), 'timings': dict(self.step_timings),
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
        self.call_messages = call_messages
        self.omit_tools_for_vision = _omit_tools_for_vision
        self.request_params = _request_params
        return _completion_kw

    async def _h_on_stream_end(self, ctx) -> None:
        """流结束：本步 usage 记账 + assistant 消息的 metadata.llm。"""
        if self.reasoning_started_ts is not None and self.reasoning_ended_ts is None:
            self.reasoning_ended_ts = time.monotonic()
        usage = self._last_step_usage
        model = self.model_for_user or ""
        tracker = self.usage_session
        if tracker is not None:
            tracker.add_step(model, usage)
        mark = self.mark_timing
        timings = self.step_timings or {}
        if not self._ts_step_end_marked and (
            "first_text_chunk" in timings or "first_stream_chunk" in timings
        ):
            self._ts_step_end_marked = True
            if mark:
                mark("step_end")
        self.last_call_meta = build_llm_call_meta(
            model=model,
            usage=usage,
            cache_stats=extract_context_cache_stats_from_usage(self._last_stream_usage_raw),
            finish_reason=self._stream_finish_reason,
            step=ctx.step + 1,
            duration_s=time.time() - (self._step_started_at or time.time()),
            request_params=self.request_params,
            time_to_first_token_ms=(self.compute_ttft_ms or (lambda: 0))(),
            thinking_time_ms=(self.compute_thinking_ms or (lambda: None))(),
            text_generation_ms=(self.compute_text_generation_ms or (lambda: 0))(),
        )

    async def _h_after_tool(self, call, result, ctx):
        """结果整形（终端折叠归一 + agent_blocks 兜底 + pending_question staging）
        + subagent duration_seconds + ask 桥接续接。"""
        tool_name = call.function.name
        # ── 原基类 after_tool 体：终端结果归一 + 子 agent 提问桥接 staging ──
        acc_partial = self.acc_partial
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
                    self.auto_ask_pending_questions = _pq_qs
                    # 记住是哪个子 agent 会话在等答案，供答完后自动 subagent_continue 回传
                    self.bridge_subagent_ctx = {
                        "agent_type": str(
                            (self.parsed_tool_args or {}).get("agent_type")
                            or result.get("agent_type")
                            or "claude"
                        ).strip()
                        or "claude",
                        "session_id": _pq_sid,
                    }
        t0 = self._tool_started_at
        if (
            t0
            and tool_name in (
                "subagent_start", "subagent_continue", "local_claude_agent", "local_cursor_agent",
            )
            and isinstance(result, dict)
        ):
            result.setdefault("duration_seconds", round(time.time() - t0, 1))
        # 桥接收尾（内联 15986 同源）：替子 agent 转呈的提问答完 → 下一步自动 subagent_continue
        if tool_name == "ask_user_question" and self.bridge_subagent_ctx:
            if isinstance(result, dict) and result.get("status") == "answered":
                self.auto_continue_subagent = {
                    **self.bridge_subagent_ctx,
                    "answers": result.get("answers"),
                }
            self.bridge_subagent_ctx = None
        return result

    async def _h_on_loop_start(self, ctx) -> None:
        """入场帧：context_projection_l1（循环侧 staged 时）。"""
        _proj_l1 = self.context_projection_l1
        if _proj_l1 is not None:
            await ctx.emit(_ev.ProductEvent('context_projection_l1', {
                'type': 'context_projection_l1', 'conversation_id': ctx.conversation_id,
                'context_projection_l1': _proj_l1,
            }, ensure_ascii=False))

    async def _h_on_event(self, event, ctx):
        """流事件透传，在首个实质 chunk / 首个正文处发流式计时帧。"""
        tname = type(event).__name__
        if tname in ("TextDelta", "ReasoningDelta", "ToolCallStarted", "ToolCallArgsDelta"):
            if not self._timing_stream_emitted and self.timings_stream is not None:
                self._timing_stream_emitted = True
                await ctx.emit(_ev.ProductEvent('step_timings_stream', {
                    'type': 'step_timings_stream', 'conversation_id': ctx.conversation_id,
                    'run_id': (self.chat_run_id or ""), 'timings': self.timings_stream,
                }))
        if tname == "TextDelta" and not self._timing_final_emitted and self.timings_final is not None:
            self._timing_final_emitted = True
            await ctx.emit(_ev.ProductEvent('step_timings_final', {
                'type': 'step_timings_final', 'conversation_id': ctx.conversation_id,
                'run_id': (self.chat_run_id or ""), 'timings': self.timings_final,
            }))
        return event

    async def _h_on_tool_executing(self, call, idx, ctx) -> None:
        """产品 tool_start 帧 + 流打开 ToolResultDelta（紧随 ToolExecuting 之后）。"""
        tool_name = call.function.name
        tool_args_text = self.tool_args_text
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
        mark = self.mark_timing
        timings = self.step_timings or {}
        timing_on = bool(self.timing_enabled)

        delta = chunk.choices[0].delta if (getattr(chunk, "choices", None)) else None
        has_think = bool(delta is not None and (
            getattr(delta, "reasoning_content", None) or getattr(delta, "thinking", None)
            or getattr(delta, "reasoning", None)))
        has_text = bool(delta is not None and getattr(delta, "content", None))
        has_tool = bool(delta is not None and getattr(delta, "tool_calls", None))

        # 首 token 打点 + timings_stream staging
        if not self._ts_first_chunk_marked and (has_think or has_text):
            self._ts_first_chunk_marked = True
            if mark:
                mark("first_stream_chunk")
                if has_think:
                    mark("first_thinking_chunk")
                if has_text:
                    mark("first_text_chunk")
            if timing_on:
                self.timings_stream = {
                    k: timings[k]
                    for k in ("completion_kw_built", "llm_call_start", "llm_call_await_start",
                              "first_stream_chunk", "first_thinking_chunk", "first_text_chunk")
                    if k in timings
                }
        # 真实 TTFT：跳过 role-only 空开场帧
        if delta is not None and not self._ts_substantive_marked and (has_think or has_text or has_tool):
            self._ts_substantive_marked = True
            if mark:
                mark("first_substantive_chunk")

        # usage / finish_reason —— 只存在于原始 chunk，进不了事件流，故需本 seam
        raw_usage = getattr(chunk, "usage", None)
        if raw_usage is None and isinstance(chunk, dict):
            raw_usage = chunk.get("usage")
        if raw_usage is not None:
            self._last_stream_usage_raw = raw_usage
        parsed_usage = parse_usage_from_chunk_or_response(chunk)
        if parsed_usage:
            self._last_step_usage = parsed_usage
        if getattr(chunk, "choices", None):
            fr = getattr(chunk.choices[0], "finish_reason", None)
            if fr:
                self._stream_finish_reason = fr

        if has_text:
            txt = delta.content
            logger.info(
                f"[{ctx.request_id}] [TEXT流式] "
                f"{(txt or '').replace(chr(13), chr(92) + 'r').replace(chr(10), chr(92) + 'n')}"
            )
            self.assistant_message = (self.assistant_message or "") + txt
            if self.reasoning_started_ts is not None and self.reasoning_ended_ts is None:
                self.reasoning_ended_ts = time.monotonic()
            if not self._timing_final_staged:
                self._timing_final_staged = True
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
                    self.timings_final = ft
            tts = self.tts_synth
            if tts is not None:
                try:
                    tts.feed(txt)
                except Exception:
                    pass

        if delta is not None:
            for attr in ("reasoning_content", "thinking", "reasoning"):
                rchunk = getattr(delta, attr, None)
                if isinstance(rchunk, str) and rchunk:
                    if self.reasoning_started_ts is None:
                        self.reasoning_started_ts = time.monotonic()
                    if not self._ts_first_thinking_ms_marked:
                        self._ts_first_thinking_ms_marked = True
                        if mark:
                            mark("first_thinking_ms")
                    self.reasoning_message_content = (self.reasoning_message_content or "") + rchunk
                    break

        # tool_calls 分片累积：供取消快照复原"打断时已生成到哪"
        if has_tool:
            acc = self._accumulated_tool_calls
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
        stage = self.drv_stage_tool_slot
        i = int((self._dispatch_slot or 0))
        if stage is not None:
            stage(i)
        gate = await self._gate_tool(call, ctx)
        if gate.action is ToolAction.DENY:
            # 内联 15542-15586 帧序：DENY 槽同样走 ready(改写后)/executing/tool_start/
            # 流开启 set{}，内核 DENY 短路不发这些帧 → 在此补齐
            tcd = self.tool_calls_dict or []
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
        ``runner.skip_kind`` 告诉循环走哪条日志/展示路径。"""
        tool_name = self.tool_name
        i = self.slot_index
        tool_calls_dict = self.tool_calls_dict

        _coerced, _coerced_res = await _flowdoc_coerce_write_to_read_if_gate_blocked(
            tool_name=tool_name,
            parsed_tool_args=self.parsed_tool_args,
            user_id=ctx.user_id,
            conversation_id=ctx.conversation_id,
            flops_authorization=self.flops_authorization,
            tool_calls_dict=tool_calls_dict,
            assistant_msg=self.assistant_msg,
            slot_index=i,
        )
        if _coerced and _coerced_res is not None:
            self.skip_kind = "flowdoc"
            return ToolGate.deny(_coerced_res)

        if self.tool_args_malformed:
            fail_kind = self.tool_args_fail_kind
            parse_err = self.tool_args_parse_err
            tool_args_text = self.tool_args_text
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
            self.skip_kind = "malformed"
            return ToolGate.deny({
                "success": False,
                "error": _malformed_err,
                "tool_args_malformed": True,
                "tool_args_fail_kind": fail_kind or "truncated",
            })

        self.skip_kind = None
        return ToolGate.proceed()

    async def _block_wait(self, ctx, kind):
        """通用阻塞等待异步生成器：轮询已解出的结果，间歇发保活帧。
        产品经 runner 属性提供 ``<kind>_poll``（async () -> result|None）及可选
        ``<kind>_keepalive`` / ``_timeout`` / ``_timeout_result``（None = 用默认）。"""
        def _a(suffix, default):
            v = getattr(self, f"{kind}{suffix}", None)
            return default if v is None else v

        poll = _a("_poll", None)
        keepalive = _a("_keepalive", ": ask-keepalive\n\n")
        interval = _a("_poll_interval", 1.0)
        keepalive_every = _a("_keepalive_every", 15.0)
        timeout = _a("_timeout", float(ASK_USER_QUESTION_WAIT_SECONDS))
        timeout_result = _a("_timeout_result", {"success": False, "status": "timeout"})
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
        tool_name = call.function.name
        if (
            tool_name == "ask_user_question" and isinstance(result, dict)
            and result.get("status") == "presented"
            and isinstance(result.get("questions"), list)
        ):
            # 与内联 16723 同源：写 aq redis 记录 + PUI 标记 + 尾截断 + 落库 + APNs，
            # 事件（ask_user_question_required / Suspended）staged 进 aq_events。
            self.current_tool_result = result
            stage_ask_user_question(self, ctx, idx, self.tool_calls_dict or [])
            _suspend_marker = None
            for _e in self.aq_events or []:
                if isinstance(_e, _ev.Suspended):
                    _suspend_marker = _e.marker
                    continue
                await ctx.emit(_e)
            if self.aq_suspend:
                return InteractionPlan.suspend(_suspend_marker or {
                    'kind': 'ask_user_question', 'tool_name': 'ask_user_question',
                    'index': idx, 'done': True,
                })
            return InteractionPlan.wait(self._block_wait(ctx, "ask"))
        # 敏感命令二次确认：产品 staging（tmp 预放行 / 审核 / 挂起 / 退回重想 / 阻塞等待）。
        # 不走帧发射层默认：那边会把 staged 的 Suspended 先 emit 一次、循环又发一次。
        if isinstance(result, dict) and result.get("requires_double_check"):
            prep = self.drv_safety_prepare
            if prep is not None:
                handled, result = await prep(call, result, idx)
                if not handled:
                    return InteractionPlan.cont(result)
                _suspend_marker = None
                for _e in self.safety_review_events or []:
                    if isinstance(_e, _ev.Suspended):
                        _suspend_marker = _e.marker
                        continue
                    await ctx.emit(_e)
                if self.safety_suspend:
                    return InteractionPlan.suspend(_suspend_marker or {
                        'kind': 'sensitive_review', 'tool_name': call.function.name,
                        'index': idx, 'done': True,
                    })
                if self.safety_rejected:
                    return InteractionPlan.cont((self.safety_result if self.safety_result is not None else result))
                if self.safety_poll is not None:
                    return InteractionPlan.wait(self._block_wait(ctx, "safety"))
                return InteractionPlan.cont((self.safety_result if self.safety_result is not None else result))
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
            if SUSPEND_RESUME_USER_INPUT and not self.bridge_subagent_ctx:
                return InteractionPlan.suspend({
                    'kind': 'ask_user_question', 'tool_name': 'ask_user_question',
                    'index': idx, 'done': True,
                })
            return InteractionPlan.wait(self._block_wait(ctx, "ask"))
        if isinstance(result, dict) and result.get("requires_double_check"):
            stage = self.safety_stage   # loop 侧注入的 () -> None（跑 _stage_safety_review）
            if callable(stage):
                stage()
            for _e in (self.safety_review_events or []):
                await ctx.emit(_e)
            if self.safety_suspend:
                return InteractionPlan.suspend(self.safety_suspend_marker or {
                    'kind': 'sensitive_review', 'tool_name': tool_name, 'index': idx, 'done': True,
                })
            if self.safety_rejected:
                return InteractionPlan.cont((self.safety_result if self.safety_result is not None else result))
            if self.safety_poll is not None:
                return InteractionPlan.wait(self._block_wait(ctx, "safety"))
            return InteractionPlan.cont((self.safety_result if self.safety_result is not None else result))
        return InteractionPlan.cont()

    async def _h_prepare_dispatch(self, tool_calls, ctx):
        """dispatch 改写：静默开包/invoke_skill 前后插 + pre-dispatch save。"""
        stage = self.drv_stage_dispatch
        if stage is None:
            return None
        return stage(tool_calls)

    async def _h_build_tool_message(self, call, result, ctx):
        """产品 tool 消息形态（ensure_ascii=False 的 JSON 序列化）。"""
        tcd = self.tool_calls_dict or []
        i = int((self.slot_index or 0))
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
        conversation = self.conversation or {}
        tool_name = call.function.name
        parsed_tool_args = self.parsed_tool_args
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
        post = self.drv_post_tool_slot
        if post is not None:
            post(call.function.name, result)
        self._dispatch_slot = int((self._dispatch_slot or 0)) + 1

    async def _h_on_step_end(self, ctx) -> None:
        """tool 步收尾：skill/vision 注入、边界 drain、逐步保存（闭包）+ 帧发射。"""
        if not self.had_tools:
            return
        fin = self.drv_finish_tool_step
        if fin is None:
            return
        out = fin() or {}
        _te_sse = self.drv_task_event_sse
        for _te in out.get("task_events") or []:
            if _te_sse is not None:
                await ctx.emit(_te_sse(_te))
        _inj_sse = self.drv_user_injection_sse
        for _inj in out.get("user_injections") or []:
            if _inj_sse is not None:
                await ctx.emit(_inj_sse(_inj))
        if out.get("history_revision"):
            await ctx.emit(_ev.ProductEvent('history_revision', out["history_revision"], ensure_ascii=False))
        # step_complete 之前补一帧"思考中"（inline 16269：刷新后仍见思考态）
        await ctx.emit(_ev.ReasoningDelta(phase="start"))
        # 真实进展 → 清零 resume_count，避免长会话被自动 resume 上限误杀（inline 17454）
        note = self.drv_note_run_progress
        if note is not None:
            note()

    async def _h_on_cancelled(self, ctx) -> None:
        """取消收尾：流中/派发中 → 打断快照；步顶干净态 → 帧发射层简单尾注。"""
        snap = self.drv_persist_cancel_snapshot
        if snap is not None and (
            self._in_dispatch
            or self.assistant_message
            or self.reasoning_message_content
            or self._accumulated_tool_calls
        ):
            snap()
            return
        # 步顶干净态：补打断尾注 + 落库（原基类 on_cancelled 体）
        run_hooks = self.run_hooks
        conversation = (self.conversation or {})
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
        r = (reasoning or "").strip()
        _rs, _re = self.reasoning_started_ts, self.reasoning_ended_ts
        chat_run_id = (self.chat_run_id or "")
        last_meta = self.last_call_meta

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
        run_hooks = self.run_hooks
        conversation = (self.conversation or {})
        assistant_text = (self.assistant_message or "")
        reasoning_text = (self.reasoning_message_content or "")

        if run_hooks is not None:
            drained = run_hooks.try_drain_at_turn_end(
                conversation, ctx.messages, ctx.llm_messages,
                assistant_text=assistant_text, reasoning_text=reasoning_text,
            )
            if drained:
                _te_sse = self.drv_task_event_sse
                for _te in drained:
                    try:
                        if _te_sse is not None:
                            await ctx.emit(_te_sse(_te))
                    except Exception:
                        pass
                return TurnDecision.keep_going()

        try_continue = self.drv_try_continue_with_send_queue
        if try_continue is not None:
            consumed = try_continue(assistant_text, reasoning_text)
            if consumed:
                _sq_sse = self.drv_send_queue_trigger_sse
                try:
                    if _sq_sse is not None:
                        await ctx.emit(_sq_sse(consumed))
                except Exception:
                    pass
                return TurnDecision.keep_going()

        return TurnDecision.auto()

    async def _h_finalize(self, ctx, reason: str) -> None:
        """post-loop 收束：调度记忆蒸馏后台任务（RunLifecycleHooks 适配）。"""
        run_hooks = self.run_hooks
        final_conversation = self.final_conversation
        final_messages = self.final_messages
        if run_hooks is None or final_conversation is None or final_messages is None:
            return
        run_hooks.schedule_memory_steward_post_loop(
            final_conversation=final_conversation,
            final_messages=final_messages,
            bound_agent=(self.bound_agent or ""),
            model_for_user=(self.model_for_user or ""),
            chat_run_id=(self.chat_run_id or ""),
            _extract_text_from_message_content=_extract_text_from_message_content,
        )

    async def _h_on_loop_end(self, ctx) -> None:
        """run 收尾：最终落库/usage_runs/标题 agent（闭包）→ usage 帧（终帧之前）。"""
        fin = self.drv_finish_run
        if fin is not None:
            await fin()
        final_conversation = (self.final_conversation
                              or self.conversation or {})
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
                    async for event, result in self._dispatch_streaming(run_call, ctx, idx):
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
            self.had_tools = had_tools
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

    async def _execute_tool_slot(self, call: Any, stream_sink: Any) -> Any:
        """内核 ToolExecutor seam 的本类实现（原 chat_dispatch._FlopsExecAdapter，
        scratch 三键随收编溶为实例属性）：补齐产品维度（当前打开的工具包 →
        tool_domains），并把工具的流式增量同时喂给打断快照累积器。"""
        self._tool_started_at = time.time()
        acc: Dict[str, Any] = {}
        self.acc_partial = acc
        _downstream = stream_sink

        def _sink(delta: dict) -> None:
            # 累积完整原始输出：打断时落库回看 + 完成时作为折叠的原始来源
            _merge_tool_result_chunk_delta(acc, delta)
            if _downstream is not None:
                _downstream(delta)

        return await _flops_tool_executor.execute(
            call,
            ToolContext(
                user_id=self.user_id,
                conversation_id=self.conversation_id,
                function_name=call.function.name,
                tool_domains=self.tool_domains_current or ["/tools"],
                client_ip=self.client_ip,
                stream_sink=_sink,
            ),
        )

    async def _dispatch_streaming(self, call: Any, ctx: Any, idx: int):
        """一次带流式支持的工具执行（AgentLoop._dispatch 的移植）。

        执行经 stream_sink 每推一个 delta 便 yield 一条
        ``(ToolResultDelta, None)``，收尾 yield ``(None, result)`` 携带返回值。
        """
        q: asyncio.Queue = asyncio.Queue()

        async def _exec_task():
            try:
                return await self._execute_tool_slot(call, q.put_nowait)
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

# 进行中 run 的 K_conv / K_agent 暂存（仅进程内存，run_id -> (kconv, kagent)）。
# 设计：加密对话的密钥运行期一律不进 keystash，只在宿主 SIGTERM 早期 wrapper 里把
# 这张表 flush 进 keystash 供新进程 recovery take。模块内存而非 Run 字段：续起 run
# 在前奏（load+解密）阶段还没有 Run 对象，且 SIGTERM 时 worker task 的 contextvar
# 已不可达。端点在 run_id 确定后登记；run 终态（_teardown_run）/ 续起失败 / 端点
# 早抛时清理。（原 server._inflight_run_keys 迁入。）
inflight_run_keys: Dict[str, Tuple[Optional[bytes], Optional[bytes]]] = {}

# 进程级注入（部署事实，startup 一次）：SSE 序列化器 / 版本号 / active-run 指针清理
# / 会话日志开启器。
_sse_serializer: Any = None
_server_version: str = ""
_active_run_cleaner: Any = None
_session_log_opener: Any = None


def set_sse_serializer(fn: Any) -> None:
    global _sse_serializer
    _sse_serializer = fn


def set_server_version(v: str) -> None:
    global _server_version
    _server_version = str(v or "")


def set_active_run_cleaner(fn: Any) -> None:
    global _active_run_cleaner
    _active_run_cleaner = fn


def set_session_log_opener(fn: Any) -> None:
    global _session_log_opener
    _session_log_opener = fn


# 执行端在途任务喊停（WS 传输是宿主部署事实）：startup 经 setter 注入。
# run.stop() 生效时经 Run.on_stop 触发 —— 检查点轮询只能停在边界，用户机器上
# 正在跑的子进程需要有人当场去 terminate（RUN_UNIFICATION §1 修订第 3 条）。
_executor_inflight_cancel: Any = None


def set_executor_inflight_cancel(fn: Any) -> None:
    global _executor_inflight_cancel
    _executor_inflight_cancel = fn


# 侧栏刷新通知（进程内 SSE 基础设施在宿主）：startup 经 setter 注入。
_sidebar_refresh_notifier: Any = None


def set_sidebar_refresh_notifier(fn: Any) -> None:
    global _sidebar_refresh_notifier
    _sidebar_refresh_notifier = fn

def _estimate_chat_primary_system_prompt_sizes(
    r: Any,
    user_id: str,
    conversation: dict,
) -> Optional[Tuple[int, int]]:
    """
    与 chat_stream 每步首条 system（build_chat_system_prompt_content）同口径，返回
    (字符数, CJK-aware token 估值)。token 走 estimate_tokens 在真原文上算（中英文分别
    1.7 / 4.0 字符/tok ×1.15）——比 latin 粗折准得多，环形 system 段不再低估。
    不含 tools schema（见 _estimate_chat_tools_schema_l1_sizes）；tool 消息软裁剪与
    read_page_subagent/search_engine 等剥离仅在最终 llm_messages 上发生，本估算与构造
    system_msg 时一致。失败 → None。
    """
    if not r or not user_id or not isinstance(conversation, dict):
        return None
    try:
        opened_packages = conversation.get("opened_tool_packages") or []
        if not isinstance(opened_packages, list):
            opened_packages = []
        opened_packages = [
            p.strip()
            for p in opened_packages
            if isinstance(p, str) and p.strip() and p.startswith("/tools/") and p != "/tools"
        ]
        skill_overlay = conversation.get("skill_tool_package_overlay") or []
        if not isinstance(skill_overlay, list):
            skill_overlay = []
        effective_opened = _merge_opened_and_skill_overlay(opened_packages, skill_overlay)
        online_executors = _list_online_local_executors(user_id)
        session_default_device_id = _session_default_device_id_for_prompt(conversation, online_executors)
        package_catalog = get_available_domains()
        opened_package_prompts = get_opened_package_prompts(effective_opened)
        skill_cat = conversation.get("skill_catalog") if isinstance(conversation.get("skill_catalog"), list) else []
        active_meta = (
            conversation.get("active_skill_meta")
            if isinstance(conversation.get("active_skill_meta"), dict)
            else {}
        )
        active_prompt = str(conversation.get("active_skill_prompt") or "")
        _cc_for_runtime = conversation.get("client_context")
        if not isinstance(_cc_for_runtime, dict) or not _cc_for_runtime:
            _cc_for_runtime = None
        runtime_dict = build_runtime_context_dict(
            opened_tool_packages=opened_packages,
            tool_catalog=get_tool_catalog_json(include_root=True, include_parameters=False),
            online_executors=[
                {
                    "device_id": ex.get("device_id"),
                    "device_name": ex.get("device_name"),
                    "capabilities": ex.get("capabilities", []),
                    "workspace_skills": _normalize_workspace_skills_list(ex.get("workspace_skills")),
                    "workspace_root": ex.get("workspace_root", ""),
                    "updated_at": ex.get("updated_at", ""),
                    "last_heartbeat_at": ex.get("last_heartbeat_at", ""),
                }
                for ex in online_executors
            ],
            session_default_device_id=session_default_device_id or None,
            executor_memory=_load_executor_memory(user_id),
            executor_selection_policy=_LLM_EXECUTOR_SELECTION_POLICY,
            glossary=_LLM_RUNTIME_GLOSSARY,
            skill_catalog=skill_cat,
            skill_tool_package_overlay=skill_overlay,
            active_skill_meta=active_meta,
            active_skill_prompt=active_prompt,
            client_context=_cc_for_runtime,
        )
        bound_agent_id = str(conversation.get("bound_agent_id") or "").strip()
        if not bound_agent_id or not is_valid_bound_agent_id(bound_agent_id):
            ensure_user_has_at_least_one_agentf_soul(r, user_id)
            aids = list_agentf_soul_agent_ids(r, user_id)
            bound_agent_id = aids[0] if aids else "default"
        ensure_agent_soul_file_exists(r, user_id, bound_agent_id)
        soul_raw = get_soul_text_for_agent(r, user_id, bound_agent_id)
        _mem_ref_platform = build_platform_system_body_for_memory_dedupe(
            package_catalog,
            runtime_dict,
            opened_package_prompts,
            glossary=runtime_dict.get("glossary"),
        )
        _mem_sec = get_agent_memory_system_section_text(
            r,
            user_id,
            bound_agent_id,
            extra_reference_text=_mem_ref_platform,
        )
        system_content = build_chat_system_prompt_content(
            soul_raw,
            _mem_sec,
            package_catalog,
            runtime_dict,
            opened_package_prompts,
        )
        return len(system_content), estimate_tokens(system_content)
    except Exception as exc:
        logger.debug("context_projection_l1 primary system size estimate failed: %s", exc)
        return None

def _estimate_chat_tools_schema_l1_sizes(
    r: Any,
    user_id: str,
    conversation: dict,
) -> Optional[Tuple[int, int]]:
    """
    与 chat_stream 每步传入 litellm 的 tools 列表同口径：build_available_tools_for_chat 结果
    的 JSON。返回 (字符数, CJK-aware token 估值)。工具中文描述 + JSON 密度都让 latin 粗折
    低估，token 走 estimate_tokens 在真 JSON 上算。多模态首轮省略 tools 时实际请求会更小，
    此处按「带工具」估算偏保守。失败 → None。
    """
    if not r or not user_id or not isinstance(conversation, dict):
        return None
    try:
        opened_packages = conversation.get("opened_tool_packages") or []
        if not isinstance(opened_packages, list):
            opened_packages = []
        opened_packages = [
            p.strip()
            for p in opened_packages
            if isinstance(p, str) and p.strip() and p.startswith("/tools/") and p != "/tools"
        ]
        skill_overlay = conversation.get("skill_tool_package_overlay") or []
        if not isinstance(skill_overlay, list):
            skill_overlay = []
        online_executors = _list_online_local_executors(user_id)
        available_tools = build_available_tools_for_chat(
            opened_packages,
            online_executors,
            skill_overlay,
            user_id=user_id,
            # 与实际发 LLM 的工具列表同口径：视觉模型会摘掉 read_image，估算需一致。
            model_id=get_conversation_model(user_id, conversation),
        )
        tools_json = json.dumps(available_tools, ensure_ascii=False)
        return len(tools_json), estimate_tokens(tools_json)
    except Exception as exc:
        logger.debug("context_projection_l1 tools schema size estimate failed: %s", exc)
        return None
