"""FlopsRunner —— Flops 产品对 ``flops_agent.Runner`` 的实现。

**位置刻意在产品层**：框架里出现产品专用 Runner，就等于产品知识又住回框架了。

现状（2026-07-23，框架塌缩完成）：**框架 ``Runner.drive()`` → ``loop()`` 是唯一生产
路径**。``FlopsRunner.loop()`` 只是生命周期外壳（prelude 帧 → pre-loop 装配 →
``super().loop()`` 框架步循环 → 错误归类 → 收尾），步循环本身（取消 /
step++ / suspend / should_continue / LoopFinished）归框架，驱动本类 ``run_step()``
（一步的产品步体）。每个覆写点是框架钩子的**直接实现**（``plan_step`` /
``build_request`` / ``on_chunk`` / ``on_event`` / ``on_stream_end`` / ``build_reply``
/ ``prepare_dispatch`` / ``before_tool`` / ``after_execute`` / ``after_tool`` /
``build_tool_message`` / ``on_step_end`` / ``on_cancelled`` / ``on_loop_end`` /
``finalize`` …）：无 ``_h_*`` 间接层、无 ``ctx`` 事件队列、无 ``drv_*`` 驱动层 ——
钩子直接调私有 helper（``_prepare_step`` / ``_safety_prepare`` / ``_finish_run``
/ ``on_cancelled`` 等）并 ``await self.emit(事件对象)``，
``FlopsRunner.emit`` 收口 wire 序列化。

``_block_wait`` / 模块级 ``stage_*`` / ``_tool_calls_to_dict`` 是内部 helper，
非覆写点。改帧格式 / 分发顺序 / 收尾整形前后，跑
``backend/tests/server_golden_harness.py --check`` 锁字节级 SSE 契约。
"""
from __future__ import annotations

from .llm_call_identity import new_call_identity, scope_sse, tool_call_identity
from agent.conversation_system.data import inbound as durable_inbound
from agent.conversation_system import durable_input
from agent.conversation_system import context_usage
from agent.conversation_system.store import send_queue_count


from typing_extensions import override
import asyncio
import copy
import functools
import json
import logging
import time
import uuid
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, List, Mapping, MutableSequence, Optional, Sequence, Tuple, Set, cast

from agent.conversation_system.tool_repeat_guard import repeated_tail_tool, TOOL_REPEAT_LIMIT
from infra import redis_clients
from flops_agent import Interaction, InteractionRequest, Runner, StepPlan
from agent.crypto_system import keystash as _keystash
from flops_agent.entities.query import Contributor, Query
from flops_agent.entities.contracts import (
    FinishStreamChunk,
    ReasoningStreamChunk,
    StreamChunk,
    TextStreamChunk,
    ToolCallStreamChunk,
)
from flops_agent.tools.schema import parse_tool_arguments
from flops_agent.entities import events as _ev
from flops_agent.seams.database import sync_session as _kernel_sync_session
from flops_agent import RunStatus
from agent.tools.registry import ToolContext
from flops_agent.engine.interaction import (
    Interaction,
    ToolAction,
    ToolGate,
    TurnDecision,
    UNSET as _INTERACT_UNSET,
)
from agent.llm_system.terminal_normalize import finalize_exec_terminal_result
from agent.tools.flowdoc.gate import _flowdoc_coerce_write_to_read_if_gate_blocked  # pyright: ignore[reportPrivateUsage]
from agent.tools.internal_args import strip_internal_tool_args
from agent.conversation_system.message_normalize import (
    format_message_metadata,
)
from agent.tools.sensitive.review import (
    _get_ask_user_question_key,  # pyright: ignore[reportPrivateUsage]
    _get_sensitive_review_key,  # pyright: ignore[reportPrivateUsage]
)
from agent.tools.tool_defs import (
    ASK_USER_QUESTION_TTL_SECONDS,
    ASK_USER_QUESTION_WAIT_SECONDS,
    SENSITIVE_REVIEW_TTL_SECONDS,
    SUSPENDED_USER_INPUT_TTL_SECONDS,
    SUSPEND_RESUME_USER_INPUT,
)
from subsystems.inbox_system import emitters
from subsystems.push_system.apns import push_event as apns_push_event, spawn_push
from .chatv2_state_impl import ChatV2RunStore
from . import run_memory_snapshot
from .interrupt_helpers import (
    build_cu_collab_overlay_answers,
    claim_interaction_resume,
    cleanup_interaction_record,
    clear_cu_collab_pause,
    clear_inflight_awaiting,
    delete_pending_interaction_key_if_owned,
    get_cu_collab_pause,
    get_pending_user_interaction,
    interaction_markers_match,
    is_interaction_still_pending,
    record_cu_collab_pause,
    set_inflight_awaiting,
)
from .store import (
    LAYOUT_META_FIELDS,
    pending_task_events_key,
    update_root_meta_active_summary_id,
)
from .task_events import (
    _drain_pending_task_events_into_messages,  # pyright: ignore[reportPrivateUsage]
    apply_drained_task_events_into_messages,
    peek_pending_task_events,
    send_queue_trigger_sse,
    task_event_injection_sse,
    task_event_message_ids,
)
_ORIG_DRAIN_TASK_EVENTS = _drain_pending_task_events_into_messages
from agent.usage_system.metering import (
    ConversationUsageTracker,
    build_llm_call_meta,
    extract_context_cache_stats_from_usage,
    parse_usage_mapping,
    reset_conversation_usage_tracker,
    set_conversation_usage_tracker,
    stream_extra_kwargs_for_usage,
)
from agent.llm_system import error_reporting as _err_report
try:
    from agent.llm_system.proxy_config import llm_proxy_env_for_model  # pyright: ignore[reportAssignmentType] —— try/except 双分支同名兜底类，两者结构等价但类型上不同源，无 proxy_config 时走下方 no-op 兜底
except Exception:
    class llm_proxy_env_for_model:  # type: ignore[no-redef]
        """proxy_config 不可用时的 no-op 兜底（与 server 同款）。"""
        def __init__(self, _model_id: str) -> None: ...
        def __enter__(self) -> "llm_proxy_env_for_model": return self
        def __exit__(self, *_a: Any) -> None: return None
from agent.llm_system.auxiliary_model import get_litellm_api_key, get_litellm_model_and_kwargs, missing_api_key_message
from agent.llm_system.cobrowser_layout import (
    apply_cobrowser_layout_after_browser_tool,
)
from agent.llm_system.cocoder_layout import (
    apply_cocoder_layout_after_terminal_close,
    apply_cocoder_layout_after_terminal_open,
)
from agent.llm_system.cowriter_layout import (
    apply_coplanner_layout_after_flowtask_tool,
    apply_cowriter_layout_after_flowdoc_tool,
)
from agent.llm_system.dashscope_cache import maybe_apply_dashscope_context_cache
from agent.llm_system.reasoning_wire import wire_assistant_messages_for_model
from agent.llm_system import responses_metadata
from agent.llm_system.stream_chunks import ResponsesStateFinishChunk, ReasoningEvidenceFinishChunk
from flops_agent.entities.contracts import ProviderStreamChunk
from agent.llm_system import request_log
from agent.conversation_system import protected_reply, reply_recommendations, run_thinking
from agent.conversation_system.agent_run_crypto import AgentRunCrypto, active_agent_run_crypto, open_interaction, seal_interaction
from agent.conversation_system.request_intent import ChatRequest
from agent.llm_system.request_log import write_llm_request_log
from agent.llm_system import request_capture
from agent.llm_system.stream_diagnostics import EmptyLLMResponseError, UnusableLLMResponseError, MANAGED_RETRY_KWARG
from agent.llm_system.responses_diagnostics import safe_usage
from flops_agent.engine.stream import StreamAccumulator
from agent.llm_system.thinking_config import (
    default_thinking_strength_for_model,
    silent_reply_rescue_plan_for_model,
    thinking_kwargs_smart,
)
from agent.llm_system.vision_caps import get_model_vision_capabilities
from agent.llm_system.wire_prep import (
    attach_wire_native_history,
    balance_tool_calls_for_wire,
    build_llm_messages_with_read_pages_display_stripped,
    convert_nonfirst_system_to_user_for_local_models,
    strip_image_url_parts_for_nonvision_model,
    materialize_image_urls_as_base64_for_model,
)

# ── driver 工厂依赖（原 server 绑定原样解析）──
from agent.identity_system.storage import (
    resolve_conversation_bound_agent_id,
    get_agent_memory_system_section_text,
)
from agent.conversation_system import run_finalize as _run_finalize
from agent.conversation_system.compress import (
    apply_compaction_snapshot,
    automatic_compaction_running,
    await_context_compaction_if_past_hard_limit,
    build_context_projection_l1_for_api,
    combined_projection_decision_tokens,
    context_compress_enabled,
    context_wire_safe_tokens,
    emergency_trim_wire_messages,
    estimate_tokens,
    model_max_input_tokens_for,
    repair_stale_context_summary,
    prepare_context_projection,
    run_forced_compaction_exclusive,
    run_manual_compaction_exclusive,
    schedule_async_compaction_if_idle,
    translate_compaction_outcome,
    verbatim_hard_max_tokens,
)
from agent.conversation_system.context_token_telemetry import (
    build_final_wire_token_estimate,
    with_provider_prompt_delta,
)
from agent.conversation_system.interrupt_helpers import (
    resolve_pending_interaction,
)
from agent.conversation_system.run_finalize import prepare_history_revision_sse_after_tool_step_save as _prepare_history_revision_sse_after_tool_step_save
from agent.conversation_system.store import (
    append_conversation_attachment_to_root_meta,
    patch_conversation_root_meta,
    pop_root_meta_skill_user_injection,
)
from agent.llm_system.model_config import MODEL_PRICE_REFERENCE, get_conversation_model
from agent.llm_system.auxiliary_model import get_auxiliary_model_id as _get_auxiliary_model_id
from agent.llm_system.prompts import (
    _LLM_EXECUTOR_SELECTION_POLICY,  # pyright: ignore[reportPrivateUsage]
    _LLM_RUNTIME_GLOSSARY,  # pyright: ignore[reportPrivateUsage]
    REPLY_STYLE_SECTION,
    RUNTIME_CONTEXT_HEADING,
    format_active_skill,
    build_runtime_context_dict,
    format_executor_skills,
    format_output_format_rules,
    format_platform_rules,
    format_runtime_context,
    format_tool_packages,
)
from agent.tools.sensitive import decision as _sens_dec
from agent.tools.chat_dispatch import (
    _flops_tool_executor,  # pyright: ignore[reportPrivateUsage]
    _merge_tool_result_chunk_delta,  # pyright: ignore[reportPrivateUsage]
    execute_tool,
)
from agent.tools.chat_toolset import (
    flops_capabilities,
    project_tools_for_caps,
    _compute_auto_open_tool_packages_prefix_plan,  # pyright: ignore[reportPrivateUsage]
    _merge_silent_on_executor_basic_for_invoke_skill_tool_calls,  # pyright: ignore[reportPrivateUsage]
    _normalize_workspace_skills_list,  # pyright: ignore[reportPrivateUsage]
    build_available_tools_for_chat,
)
from agent.tools.ref_auto_open import (
    REF_AUTO_OPEN_CALL_ID_SUFFIX,
    REF_AUTO_OPEN_SOURCE,
    build_programmatic_call_meta,
    extract_trailing_unanswered_user_flops_refs,
    resolve_ref_auto_open_packages,
)
from agent.tools.direct_subagent import (
    DIRECT_SUBAGENT_CALL_ID_SUFFIX,
    DIRECT_SUBAGENT_INTERNAL_ALLOW_UNTITLED_KEY,
    DIRECT_SUBAGENT_INTERNAL_WAKE_ON_DONE_KEY,
    build_direct_subagent_programmatic_meta,
    build_direct_subagent_tool_call,
    extract_trailing_unanswered_direct_subagent,
)
from agent.tools.slash_skill import (
    build_slash_skill_programmatic_meta,
    build_slash_skill_programmatic_tool_calls,
    extract_trailing_unanswered_slash_skill,
)
from agent.tools.executor_memory import _load_executor_memory
from agent.tools.executor_routing import _list_online_local_executors
from subsystems.resource_node_system.manager import list_online_resource_nodes as _list_online_resource_nodes
from agent.tools.executor_workspace import _get_workspace_root_for_local_tool_session
from agent.conversation_system.message_normalize import (
    _append_conversation_attachment,  # pyright: ignore[reportPrivateUsage]
    _build_agent_vision_inject_user_message,  # pyright: ignore[reportPrivateUsage]
    find_incomplete_ref_seam_idx,
    _expand_ref_markers_in_assistant,  # pyright: ignore[reportPrivateUsage]
    _normalize_ref_markers_in_assistant_sync,  # pyright: ignore[reportPrivateUsage]
    _extract_agent_vision_attachments_from_tool_result,  # pyright: ignore[reportPrivateUsage]
    enrich_projected_conversation_ref_meta,
    with_user_attachment_context,
    _maybe_enqueue_video_preview,  # pyright: ignore[reportPrivateUsage]
    _session_default_device_id_for_prompt,  # pyright: ignore[reportPrivateUsage]
    _touch_conversation_mentioned_device,  # pyright: ignore[reportPrivateUsage]
)
from agent.tools.registry import (
    get_available_domains,
    get_opened_package_prompts,
    get_tool_catalog_json,
)
from agent.tools.sensitive.review import (
    _should_skip_local_exec_sensitive_scan,  # pyright: ignore[reportPrivateUsage]
    wait_sensitive_review_decision,
)
from agent.conversation_system.title_agent import (  # pyright: ignore[reportPrivateUsage]
    _suggest_conversation_title_sync,
    build_title_agent_input,
    should_run_title_agent,
)
from agent.conversation_system.smart_summary import refresh_conversation_summary_after_turn
from agent.tools.tool_defs import SENSITIVE_REVIEW_WAIT_SECONDS
from types import SimpleNamespace
from agent.usage_system.aggregation import accumulate_user_usage_for_request
from agent.usage_system.metering import merge_usage_stats

logger = logging.getLogger(__name__)

# 手动打断时补进历史的 assistant 尾注。**唯一定义点**（server.py 的
# _CHAT_INTERRUPT_MARK 引用本常量）：continue_agent 的剥离逻辑按字面匹配它，
# 两处字面量一旦漂移，打断痕迹就剥不掉。
CHAT_INTERRUPT_MARK = "[用户手动打断回复]"

# 首 token 前的服务端驱动占位信号。文本是协议的一部分：客户端只按收到的内容渲染，
# 以后可在这里替换成任意服务端定义的 prefill 动画，无需发客户端版本。
PREFILL_PROGRESS_TEXTS = ("Thinking", "Thinking .", "Thinking ..", "Thinking ...")
PREFILL_PROGRESS_INTERVAL_SECONDS = 0.5

# 批量标题解密授权（list_conversations 挂起式 block-wait）等用户决策的超时秒数；
# 超时 → 返回密文标题列表（不阻断 agent 太久）。带 titles-keepalive 心跳防网关断连。
_TITLES_WAIT_SECONDS = 300.0


def _format_ask_answers_for_subagent(answers: Any) -> str:
    """把 ask_user_question 的用户选择(answers=[{header,question,answer}])拼成喂回子 agent 的 prompt。

    单题：直接就是选项结果本身（如 "川菜"），不加任何前缀——子 agent 刚问完，自然能对应。
    多题（一个 AskUserQuestion 里问了多个）：逐题列出 "题目：答案"，让子 agent 一一对上。
    """
    items: List[Dict[str, Any]] = []
    if isinstance(answers, list):
        answers = cast(List[Any], answers)
        for a in answers:
            if not isinstance(a, dict):
                continue
            a = cast(Dict[str, Any], a)
            if str(a.get("answer") or "").strip():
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


def _has_broadcasting_phone(redis_client: Any, user_id: str) -> bool:
    """该用户是否有任一台手机（iOS/Android）开着播报开关（presence 的 broadcast_mode=True）。

    同步 redis-py：SCAN ``flops:presence:{user_id}:*`` 游标遍历逐 key GET，命中一台即短路返回。
    刻意不复用 beacon.py 的 _scan_device_keys（那是 router 模块，未必同一 import 路径 / 同一 redis 客户端）——
    照 beacon 一样直接 SCAN 即可。broadcast_mode 是设备级开关 flag（仅 Mobile 上报），不代表正在播报，
    但足以作为「即便不到 60s 也把用户叫回来」的判据。任何异常（redis 未就绪 / 坏记录）一律视为 False。"""
    if redis_client is None or not user_id:
        return False
    try:
        pattern = f"flops:presence:{user_id}:*"
        for key in redis_client.scan_iter(match=pattern, count=500):
            try:
                raw = redis_client.get(key)
                if not raw:
                    continue
                if isinstance(raw, (bytes, bytearray)):
                    raw = raw.decode("utf-8")
                rec = json.loads(raw)
                if not isinstance(rec, dict):
                    continue
                rec = cast(Dict[str, Any], rec)
                if rec.get("platform") in ("ios", "android") and rec.get("broadcast_mode") is True:
                    return True
            except Exception:
                continue
    except Exception:
        return False
    return False


# 会话存储注入：staging 的挂起落库要用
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


async def stage_authorization_suspend(
    runner: "FlopsRunner", tool_index: int, tool_calls_dict: List[Dict[str, Any]], marker: Dict[str, Any],
) -> None:
    """通用授权挂起落库（批量标题授权 / 档 B 对话访问授权共用；与 ask/safety 的挂起段同构）。

    截断挂起 tool_call 之后未执行的尾部 tool_calls（避免 wire 悬空被误读为「已取消」）、
    写框架挂起标记（``marker`` 自带 kind + 定位信息，run_id 空则由 Runner.drive 终态补写）、
    落库。调用方随后 ``return Interaction.suspend(marker)`` —— run 真正收尾结束、active run
    撤下（不占槽），决策到达后由续起 run 重入。"""
    suspend_tcid = tool_calls_dict[tool_index]['id'] if tool_index < len(tool_calls_dict) else None
    if not suspend_tcid:
        return
    selection = runner._bound_thinking_selection()  # pyright: ignore[reportPrivateUsage] -- same product module
    if selection:
        marker = {**marker, "run_id": selection["run_id"], run_thinking.FIELD: selection}
    await runner.runtime.mark_session_suspended_async(runner.session, marker)
    run_memory_snapshot.park(
        runner.user_id,
        runner.conversation_id,
        str(getattr(runner, "chat_run_id", "") or ""),
        getattr(runner, "_memory_snapshot", None),
    )
    # 手机提醒：safety 与 ask 早就有 need_confirm 推送，授权类（批量标题 / 档 B 对话访问）一直没有
    # —— 用户在手机上对"agent 等你授权"完全无感。这是对称性漏洞而非设计选择，这里补齐。
    try:
        _kind = str((marker or {}).get("kind") or "")
        _body = "有一个对话访问授权待你确认" if _kind == "conversation_access" else "有一批对话标题待你授权解密"
        spawn_push(apns_push_event(
            redis_clients.redis_client_user, runner.user_id,
            kind="need_confirm",
            title="Flops 等你授权",
            body=_body,
            conversation_id=runner.conversation_id,
            extra={"kind": _kind},
            dedup_ttl=30,
        ))
    except Exception:
        pass
    try:
        await runner._persist_suspend_truncation(suspend_tcid)  # pyright: ignore[reportPrivateUsage] —— 同包内部共用
    except Exception as _susp_e:
        logger.warning(f"[{runner.request_id}] suspend(authorization) save failed: {_susp_e}")
    notify_pending_decision(runner, str((marker or {}).get("kind") or ""))
    notify_awaiting_user(
        runner.user_id,
        runner.conversation_id,
        True,
        kind=str((marker or {}).get("kind") or ""),
        reason="suspended",
    )


def record_ask_user_question(
    runner: "FlopsRunner", questions: List[Any], tool_index: int, ttl_seconds: int,
) -> str:
    """提问登记：aq Redis 记录（客户端 GET 待答 / 自愈判活 / ``/ask/answer`` 幂等与桥接轮询的
    落点）+ APNs 提醒。挂起提问（框架路径）与桥接提问（原地等待）共用。"""
    redis_client_user: Any = redis_clients.redis_client_user
    now = datetime.now(timezone.utc).isoformat()
    run_id = str(getattr(runner, "chat_run_id", "") or "")
    runner.aq_created_at = now
    aq_record: Dict[str, Any] = {
        "status": "pending",
        "questions": questions,
        "tool_index": tool_index,
        "run_id": run_id,
        "created_at": now,
    }
    # 若本会话刚因真人操作绑定窗口而暂停，附加非敏感 (device_id, binding_id) 路由元数据，
    # 供桌面窗口边框按钮做精确匹配与原子去重（绝不串答无关的 ask_user_question）。
    pause_rec = get_cu_collab_pause(redis_client_user, runner.user_id, runner.conversation_id)
    if (
        isinstance(pause_rec, dict)
        and str(pause_rec.get("status") or "") == "pending"
        and str(pause_rec.get("binding_id") or "").strip()
        and (
            not str(pause_rec.get("run_id") or "").strip()
            or not run_id
            or str(pause_rec.get("run_id") or "").strip() == run_id
        )
    ):
        aq_record["cu_collab_device_id"] = str(pause_rec.get("device_id") or "").strip()
        aq_record["cu_collab_binding_id"] = str(pause_rec.get("binding_id") or "").strip()
        aq_record["cu_collab_interrupted_dispatched"] = bool(pause_rec.get("interrupted_dispatched"))
    redis_client_user.set(
        _get_ask_user_question_key(runner.user_id, runner.conversation_id),
        json.dumps(seal_interaction(aq_record, "questions")),
        ex=ttl_seconds,
    )
    spawn_push(apns_push_event(
        redis_client_user, runner.user_id,
        kind="need_confirm",
        title="Flops 等你选择",
        body="有一个选择题待你回应",
        conversation_id=runner.conversation_id,
        extra={"tool_name": "ask_user_question"},
        dedup_ttl=30,
    ))
    return now


def stage_ask_user_question(runner: "FlopsRunner", tool_index: int, questions: List[Any]) -> None:
    """桥接提问（子 agent 转呈，或关挂起时的独立提问）的原地等待预备：登记 + 「请回应」帧
    staged 进 aq_events。本轮不挂起 —— after_execute 随后原地轮询答案（子 agent 会话正在
    执行端等这个答案，挂起没意义）。"""
    runner.aq_questions = questions
    runner.aq_events = [
        _ev.ProductEvent('ask_user_question_required',
            {'type': 'ask_user_question_required', 'tool_name': 'ask_user_question',
             'index': tool_index, 'questions': questions},
            ensure_ascii=False)
    ]
    created_at = record_ask_user_question(runner, questions, tool_index, ASK_USER_QUESTION_TTL_SECONDS)
    set_inflight_awaiting(
        redis_clients.redis_client_user,
        runner.user_id,
        runner.conversation_id,
        kind="ask_user_question",
        run_id=str(getattr(runner, "chat_run_id", "") or ""),
        created_at=created_at,
    )
    notify_pending_decision(runner, "ask_user_question")
    notify_awaiting_user(
        runner.user_id,
        runner.conversation_id,
        True,
        kind="ask_user_question",
        reason="inflight",
    )


async def stage_safety_review(
    runner: "FlopsRunner", tool_index: int, tool_calls_dict: List[Dict[str, Any]], tool_name: str,
    parsed_tool_args: Dict[str, Any], command_text: str, cwd_text: str,
    matched_rules: Optional[List[Any]], local_decision: str, local_reason: str, local_advice: str,
    executor_ctx: Optional[Dict[str, Any]], recent_messages: Sequence[Dict[str, Any]],
) -> None:
    """敏感命令审核 + staging（原 _FlopsAgentHooks._stage_safety_review）。

    写 runner 态：safety_review / safety_review_events / safety_suspend /
    safety_rejected / safety_autoapproved（need_confirm 阻塞等待时另写
    safety_review_id）。"""
    import agent.tools.sensitive.review as _sr

    redis_client_user: Any = redis_clients.redis_client_user
    runner.safety_review = None
    runner.safety_review_events = []
    runner.safety_suspend = False
    runner.safety_rejected = False
    runner.safety_autoapproved = False

    from .message_list import MessageList, _is_on_running_event_loop  # pyright: ignore[reportPrivateUsage]
    _rev_lo = max(0, len(recent_messages) - 32)
    if isinstance(recent_messages, MessageList) and _is_on_running_event_loop():
        _rev_lo = max(_rev_lo, recent_messages.window_start)
    _review_tail = list(recent_messages[_rev_lo:])

    # 放到 worker 线程执行同步审核（含 litellm / OpenAI Responses 同步补全），
    # 避免在运行中的主 asyncio 事件循环上阻塞或触发 asyncio.run() 冲突。
    safety_review = await asyncio.to_thread(
        _sr.review_sensitive_local_command,
        command_text,
        cwd_text,
        _review_tail,
        matched_rules=matched_rules,
        local_suggested_decision=local_decision,
        local_reason=local_reason,
        local_advice=local_advice,
        user_id=runner.user_id,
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
        review_key = _get_sensitive_review_key(runner.user_id, runner.conversation_id, review_id)
        now = datetime.now(timezone.utc).isoformat()
        review_payload = {
            "review_id": review_id,
            "status": "pending",
            "run_id": str(getattr(runner, "chat_run_id", "") or ""),
            "decision": review_decision,
            "reason": safety_review.get("reason"),
            "advice": safety_review.get("advice"),
            "command": command_text,
            "cwd": cwd_text,
            "matched_rules": safety_review.get("matched_rules", []),
            "created_at": now,
        }
        redis_client_user.set(review_key, json.dumps(seal_interaction(review_payload, "review:" + review_id)),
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
            result = cast(Dict[str, Any], result)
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
            runner.user_id,
            kind="need_confirm",
            title="Flops 高风险确认",
            body=f"{_short_tool_label(tool_name)}待你回应",
            conversation_id=runner.conversation_id,
            extra={"tool_name": tool_name, "review_id": review_id, "decision": review_decision},
            dedup_ttl=30,
        ))

        if SUSPEND_RESUME_USER_INPUT:
            suspend_tcid = tool_calls_dict[tool_index]['id']
            await runner.runtime.mark_session_suspended_async(runner.session, {
                "kind": "sensitive_review",
                "review_id": review_id,
                "tool_call_id": suspend_tcid,
                "tool_name": tool_name,
                "parsed_tool_args": parsed_tool_args,
                "safety_review": safety_review,
                "run_id": (runner.chat_run_id or ""),
                run_thinking.FIELD: runner._bound_thinking_selection(),  # pyright: ignore[reportPrivateUsage] -- same product module
                "created_at": now,
                "msg_count_at_suspend": len(runner.chat_messages),
            })
            try:
                await runner._persist_suspend_truncation(suspend_tcid)  # pyright: ignore[reportPrivateUsage] —— 同包内部共用
            except Exception as _susp_e:
                logger.warning(f"[{runner.request_id}] suspend(sensitive) save failed: {_susp_e}")
            run_memory_snapshot.park(
                runner.user_id,
                runner.conversation_id,
                str(getattr(runner, "chat_run_id", "") or ""),
                getattr(runner, "_memory_snapshot", None),
            )

            notify_pending_decision(runner, "sensitive_review")
            notify_awaiting_user(
                runner.user_id,
                runner.conversation_id,
                True,
                kind="sensitive_review",
                reason="suspended",
            )
            runner.safety_suspend = True
            runner.safety_review_events.append(
                _ev.Suspended({'kind': 'sensitive_review', 'review_id': review_id,
                              'tool_name': tool_name, 'index': tool_index, 'done': True})
            )
            return

        # 阻塞等待模式：循环轮询用户决定
        runner.safety_review_id = review_id
        runner.safety_review_created_at = now
        set_inflight_awaiting(
            redis_client_user,
            runner.user_id,
            runner.conversation_id,
            kind="sensitive_review",
            review_id=review_id,
            run_id=str(getattr(runner, "chat_run_id", "") or ""),
            created_at=now,
        )
        notify_awaiting_user(
            runner.user_id,
            runner.conversation_id,
            True,
            kind="sensitive_review",
            reason="inflight",
        )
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


class PreflightError(RuntimeError):
    """开场门槛不过（没有可用模型 / 供应商 Key 未配）：文案即 str(exc)，经框架 describe_error
    原样上 Error 帧，终态 FAILED。曾是发 Error 帧后 return DONE（loop 外壳消融第 4 步改）。"""


def _strip_model_internal_args(
    parsed_tool_args: Dict[str, Any], tool_name: str
) -> Tuple[Dict[str, Any], List[str]]:
    """聊天路径的入口剥离：模型自带的 ``__`` 前缀内部参数键一律不要。

    剥离本身见 ``agent.tools.internal_args``（与 server.py 的直连端点共用同一份实现 —
    「什么算内部键」是安全不变量，两处各写一遍迟早漂移）。
    模型能自带就等于自批准：带 ``__double_check_approved: true`` 的 tool_call 会让
    ``_execute_via_executor`` 里的敏感命令扫描整条跳过（那里的门就是
    ``not args.get("__double_check_approved")``）。日志只记 key 名不记 value。
    """
    cleaned, stripped = strip_internal_tool_args(parsed_tool_args)
    if stripped:
        logger.warning(f"剥离模型自带的内部参数键 tool={tool_name} keys={stripped}")
    return cleaned, stripped


class FlopsRunner(Runner):
    """Flops 的一轮对话执行。**框架 ``Runner.loop()`` 驱动本类的 ``run_step()``** ——
    步循环（取消 / step++ / should_continue / 收束 + 终帧）归框架，
    产品只提供一步的步体（run_step）与框架钩子的直接覆写。emit 经
    ``FlopsRunner.emit`` 序列化为 SSE 字节。
    """


    @override
    def __init__(self, *, runtime: Any, session: Any, query: Any, run: Any):
        super().__init__(runtime=runtime, session=session, query=query, run=run)
        self.scratch: Dict[str, Any] = getattr(runtime, "product_scratch", None) or {}
        self.request_id: str = getattr(runtime, "request_id", "") or ""
        self._init_chat_state()

    @override
    async def drive(self) -> RunStatus:
        from .protected_wait import ProtectedConversationRun

        context = self.context
        if not isinstance(context, ProtectedConversationRun):
            keys = self.keys or {}
            agent_id = self.session.meta.get("bound_agent_id")
            if keys.get("k_agent") is None or keys.get("k_conv") is not None:
                crypto_token = active_agent_run_crypto.set(None)
                try:
                    return await super().drive()
                finally:
                    active_agent_run_crypto.reset(crypto_token)
            self._requires_bound_agent_authorization = True
            authorization = keys.get("bound_agent_authorization")
            if not isinstance(authorization, protected_reply.RunAuthorization) or (
                authorization.account_id, authorization.conversation_id, authorization.binding_revision[0]
            ) != (self.session.owner_id, self.session.session_id, agent_id):
                authorization = None
            run_crypto = keys.get("agent_run_crypto")
            if isinstance(run_crypto, AgentRunCrypto) and (
                run_crypto.authorization != authorization or run_crypto.run_id != self.run.id
                or run_crypto.agent_key != keys.get("k_agent")
            ):
                authorization = None
                run_crypto = None
            token = protected_reply.active_run_authorization.set(authorization)
            from agent.crypto_system.crypto_context import clear_active_kagent, set_active_kagent

            crypto = run_crypto if isinstance(run_crypto, AgentRunCrypto) else None
            crypto_token = active_agent_run_crypto.set(crypto)
            agent_token = set_active_kagent(crypto.agent_key) if crypto is not None else None
            try:
                return await super().drive()
            finally:
                if agent_token is not None:
                    clear_active_kagent(agent_token)
                active_agent_run_crypto.reset(crypto_token)
                protected_reply.active_run_authorization.reset(token)
        status = RunStatus.DONE
        try:
            if not self.run.stop_requested:
                await context.execute()
        except asyncio.CancelledError:
            status = RunStatus.STOPPED
            raise
        except Exception:
            status = RunStatus.FAILED
        finally:
            self.context = None
            await self.run.finish(status, emit_error=False)
            await self.runtime.settle_session_markers_async(self.session, self.run.id, None)
        return status

    async def _check_bound_agent_authorization(self) -> None:
        if not getattr(self, "_requires_bound_agent_authorization", False):
            return
        authorization = active_agent_run_crypto.get() or protected_reply.active_run_authorization.get()
        try:
            authorized = authorization is not None and await asyncio.to_thread(
                authorization.authorized, redis_clients.redis_client_user,
            )
        except Exception:
            authorized = False
        if not authorized:
            raise PreflightError("Agent 授权已失效，请解锁并重新打开对话。")

    def _init_chat_state(self) -> None:
        """一轮 chat 的全部产品状态（原 97 个 scratch 字符串键，Phase B 溶为实例属性）。

        scratch 字符串键已**全部溶解**（最后三键 ``acc_partial`` /
        ``_tool_started_at`` / ``tool_domains_current`` 随 ``on_tool_executing`` / ``_prepare_step``
        收编而入 self）；``self.scratch`` 与 ``_HookContext.scratch`` 仅为
        测试装载器兼容保留，运行期空置。"""
        # ── 请求级依赖（工厂 attach 时注入）───────────────────────────────
        self.chat_run_id = ""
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
        self._thinking_selection: Optional[run_thinking.ThinkingSelection] = None
        self.bound_agent = ""
        self.model_for_user = ""
        self._responses_items: List[Dict[str, Any]] = []
        self._responses_display: List[Dict[str, Any]] = []
        self._responses_history: Dict[str, responses_metadata.NativeHistory] = {}
        self._usage_ctx_token: Any = None        # on_loop_start 装、_reset_step_contexts 撤
        self._error_message = ""                  # describe_error 记下的用户文案，finalize 失败推送用
        self._llm_proxy_ctx: Any = None
        self._step_system_content: str = ""
        # 本 run 自动注入的记忆段定格（worker 内存，见 run_memory_snapshot）。条件具备（有快照且
        # 授权前提未变）就逐字复用；条件不具备（续起缺快照 / 授权或绑定变了）不停 run，按当前身份与
        # 权限现读一次再定格。_memory_snapshot_fallback 只记非敏感原因，供日志。
        self._memory_snapshot: Optional[run_memory_snapshot.FrozenMemory] = None
        self._memory_snapshot_fallback = ""
        self._interaction_resume_noop = False
        self._interaction_resume_marker: Optional[Dict[str, Any]] = None
        self._interaction_resume_cleaned = False
        # 本步 system 平台尾的三个输入：_prepare_step 每步刷新，build_system_prompt 现场拼平台尾
        self._pkg_catalog: List[Dict[str, str]] = []
        self._opened_prompts: str = ""
        self._runtime_ctx: Dict[str, Any] = {}
        self.user_id = ""
        self.conversation_id = ""
        self.conv_key = ""
        self.chat_messages: MutableSequence[Dict[str, Any]] = []      # 基类 messages 是 session 属性视图，故用别名
        self.client_ip = ""
        self.active_device_id: Any = None
        self.regenerate = False
        self.continue_agent = False
        self.background_trigger = False
        self._recommendation_request: Dict[str, Any] | None = None
        self._recommendation_agent: tuple[str, str, str] | None = None
        self._recommendation_background_tasks: set[tuple[str, str]] = set()
        self.send_queue_trigger = False
        self._send_queue_trigger_consumed = False
        self.inject_zwsp_user_for_llm = False
        self.resume_user_interaction: Any = None
        self.request_body: Dict[str, Any] = {}
        self.flops_auth = ""
        self.primary_cc = 0
        # hard-drain 无法把 canonical projection 压进窗口时置位；最终 wire 必须走
        # emergency trim + 再计量，不能沿用旧版“warning 后照发”的 fail-open 行为。
        self._context_hard_drain_failed = False
        # Provider-confirmed overflow recovery is per LLM step and one-shot.
        # The framework separately enforces one accepted recovery request.
        self._context_overflow_recovery_attempted = False
        self._context_overflow_recovery_status = ""
        self._context_overflow_compaction_outcome = ""
        self._context_backfill = True
        self._context_projection_tokens: Optional[int] = None
        self._context_usage_anchor: Optional[Dict[str, Any]] = None
        self._context_usage_request: Optional[Dict[str, Any]] = None
        self._context_usage_initialized = False
        self._context_usage_stream: Optional[context_usage.StreamEstimate] = None
        self._context_usage_wire_snapshot: Optional[Dict[str, Any]] = None
        self._context_usage_cache_key: Any = None
        self._context_usage_cache: Optional[Dict[str, Any]] = None
        self._step_system_token_layers: Dict[str, int] = {
            "soul": 0, "memory": 0, "platform": 0, "runtime": 0, "skills": 0,
        }
        #: run 开始时预建的 system（(已开包, 技能 overlay, 文本)）：量完尺寸给压缩规划，首步复用；事实变了就重建。
        self._prebuilt_system_prompt: Optional[Tuple[Tuple[str, ...], Tuple[str, ...], str, int]] = None
        self.tools_cc = 0
        self.main_model_for_compress = ""
        self.usage_stats_at_request_start: Any = None
        self.primary_tok: Any = None
        self.tools_tok: Any = None
        self.stream_initial_title: Any = None
        self._session_log: Any = None
        # ── 每步 LLM 流累积态（_k_prepare_step 每步复位）─────────────────
        # 正文/思考/tool_call 分片不在此重复累积——框架 self.stream_acc（活体
        # StreamAccumulator）已经现攒；打断快照等需要"目前攒出了多少"的地方直接读它。
        self.reasoning_started_ts: Any = None
        self.reasoning_ended_ts: Any = None
        self._stream_finish_reason: Any = None
        self._last_step_usage: Any = None
        self._last_stream_usage_raw: Any = None
        self._step_retry_count = 0
        self._empty_completion_count = 0
        self._attempt_serial = 0
        self._attempt_active = False
        self._attempt_recorded = False
        self._attempt_visible = False
        self._attempt_hosted = False
        self._attempt_evidence: Dict[str, Any] = {}
        self._step_failed_attempts: List[Dict[str, Any]] = []
        # 每个 Runner（即每个 chat run）独占一个 prefill task；绝不放模块全局，避免
        # 多会话互相串信号。on_loop_start 建立（run 刚起、还没进 _assemble_run_context
        # 那段准备之前），首个实质模型增量/收尾/取消都会回收。
        self._compaction_activity_task: Optional[asyncio.Task[None]] = None
        self._compaction_activity_visible = False
        self._prefill_progress_task: Optional[asyncio.Task[None]] = None
        self._prefill_progress_started_mono: Optional[float] = None
        # on_loop_start 已经起过本轮第一个 prefill task；before_llm_call 据此判断第一次
        # 调用是不是紧跟在 on_loop_start 后面（那样已经覆盖，不用再起一次），见 before_llm_call。
        self._prefill_started_at_run_start = False
        self.last_call_meta: Any = None
        self.llm_call_identity: Optional[Dict[str, Any]] = None
        self._last_context_token_estimate: Optional[Dict[str, Any]] = None
        self.call_messages: Any = None
        self.request_params: Any = None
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
        self._ts_text_chunk_marked = False
        self._ts_thinking_chunk_marked = False
        self._ts_first_thinking_ms_marked = False
        self._ts_step_end_marked = False
        self._ts_substantive_marked = False
        # ── 工具目录（每步刷新）─────────────────────────────────────────
        self.available_tools: Any = None
        self._opened_packages: List[str] = []
        self._online_executors: List[Dict[str, Any]] = []      # _step_tool_facts 刷新，available_capabilities 用
        self._online_resource_nodes: List[Dict[str, Any]] = []
        self._skill_overlay: List[str] = []
        # ── dispatch 槽位态（in_dispatch / dispatch_committed_count 由框架权威维护）──
        self.tool_calls_dict: List[Dict[str, Any]] = []
        self.assistant_msg: Any = None
        self._active_tool_index: Optional[int] = None
        self._cancel_messages_appended: bool = False
        self._cancel_persisted: bool = False
        self.slot_index = 0
        self.tool_name: Any = None
        self.parsed_tool_args: Any = None
        #: 本槽位从模型参数里剥掉的内部键（见 _strip_model_internal_args）；非空时说明
        #: 框架手里那个 tool_call 对象的 arguments 也要同步换掉（_gate_tool 里做）。
        self.stripped_internal_args: List[str] = []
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
        self.aq_created_at: str = ""
        self.aq_events: List[Any] = []
        self.ask_poll: Any = None
        self.ask_timeout_result: Any = None
        self.safety_review: Any = None
        self.safety_review_events: List[Any] = []
        self.safety_review_id: Any = None
        self.safety_review_created_at: str = ""
        self.safety_suspend = False
        self.safety_rejected = False
        self.safety_autoapproved = False
        self.safety_result: Any = None
        self.safety_poll: Any = None
        self.safety_keepalive: Any = None
        self.safety_timeout: Any = None
        self.safety_timeout_result: Any = None
        # ── 桥接 / 续跑 ─────────────────────────────────────────────────
        self.bridge_subagent_ctx: Any = None
        self._step_arrivals: List[Dict[str, Any]] = []   # 本步经 append_arrivals 落进历史的插话（on_step_end 发帧）
        self._emit_promoted_text = ""                     # 救回步提升为正文的文本，落轮前补一帧
        self.auto_ask_pending_questions: Any = None
        self.auto_continue_subagent: Any = None
        self._ref_auto_open_step_active = False
        self._ref_auto_open_started_at: Optional[float] = None
        self._ref_auto_open_attempted_anchors: Set[Tuple[str, ...]] = set()
        self._direct_subagent_step_active = False
        self._direct_subagent_started_at: Optional[float] = None
        self._direct_subagent_terminal_step = False
        self._direct_subagent_attempted_anchors: Set[str] = set()
        self._slash_skill_step_active = False
        self._slash_skill_started_at: Optional[float] = None
        self._slash_skill_attempted_anchors: Set[str] = set()
        # ── 收尾 ─────────────────────────────────────────────────────────
        self.final_conversation: Any = None
        self.final_messages: Any = None

    # ── 框架 drive() 直接驱动本类 ────────────────────────────────────────────
    #
    # drive() = accept_query（no-op）→ on_loop_start（默认）→ loop（外壳，内含
    # 框架 Runner.loop() 步循环驱动 run_step）→ finalize → run.finish。

    @override
    async def accept_query(self) -> None:
        """no-op：贡献已由 conversation_system.contribution 在端点侧落位并持久化
        （含附件 isMeta / 首条标题 / 设备绑定的产品语义）。基类会把 query.content
        再追加一遍，绝不能走；贡献落位迁入 Runner 后恢复基类语义。"""
        await self._check_bound_agent_authorization()

    @override
    async def finalize(self, status: RunStatus) -> None:
        """框架 drive() 在 loop() 之后调本方法：记忆经框架 seam
        ``Agent.schedule_remember``（后台、失败不影响本轮）。

        只在整轮**正常收束**（status=DONE 且 on_loop_end 已落 final_*）时蒸馏 ——
        挂起 / 取消 / plan.stop 的半截轮 final_* 为空或状态非 DONE，不进
        长期记忆。落库不走框架默认 persist：产品各保存点已细粒度落库。
        本轮收场也在此（loop 外壳消融第 3 步，原外壳 finally 前半段）：会话日志关闭、用量/代理
        上下文撤销、TTS 收尾（放在框架 run.finish 之前，确保即便 finish 抛也已通知合成器）、
        完成推送（只在 super().loop() 正常返回时推，含挂起 —— 与历史一致）。
        finish 之后的释放（密钥登记）在 on_run_end。"""
        from agent.tools.computer_use_visual_lifecycle import clear_run as clear_computer_use_visual_run
        await clear_computer_use_visual_run(
            self.user_id,
            self.chat_run_id or "",
            f"run_{status.name.lower()}",
            conversation_id=self.conversation_id,
        )
        from agent.tools.browser_visual_lifecycle import clear_run
        await clear_run(self.user_id, self.chat_run_id or "", f"run_{status.name.lower()}")
        await self._stop_prefill_progress()
        await self._stop_compaction_activity()
        if self._attempt_active:
            self._record_llm_attempt("cancelled" if status is RunStatus.STOPPED else "abandoned")
        await self._publish_context_usage(persist=True)
        self._reset_step_contexts()
        if getattr(self, "_session_log", None) is not None:
            try:
                self._session_log.close()
            except Exception:
                pass
        if getattr(self, "tts_synth", None) is not None:
            try:
                self.tts_synth.finish()
            except Exception:
                pass
        _total_dur = time.time() - (self.request_start_time or time.time())
        if status is RunStatus.FAILED:
            await self._cleanup_failed_interaction_resume()
            # 失败推送：不卡耗时阈值，被中途打断的对话用户更需要被叫回来（文案来自 describe_error）
            _msg = self._error_message or "本轮对话发生错误"
            logger.info(f"[{self.request_id}] {_time_offset(self.request_start_time)} ========== 错误处理完成 ==========")
            logger.info(f"[{self.request_id}] {_time_offset(self.request_start_time)} 总耗时: {_total_dur:.2f}秒")
            spawn_push(apns_push_event(
                redis_clients.redis_client_user, self.user_id, kind="turn_failed",
                title="Flops 本轮中断",
                body=(_msg[:80] + "…") if len(_msg) > 80 else _msg,
                conversation_id=self.conversation_id,
                extra={"duration_ms": int(_total_dur * 1000)},
                dedup_ttl=60,
            ))
        elif status in (RunStatus.DONE, RunStatus.SUSPENDED):
            if status is RunStatus.SUSPENDED or self.suspend_marker is not None:
                run_memory_snapshot.park(
                    self.user_id, self.conversation_id, self.chat_run_id, self._memory_snapshot,
                )
            # 完成推送：满 60s 的常规阈值；或任一台手机开着播报开关时不卡阈值。用户主动停止
            # （STOPPED）不推"已完成"—— 曾在 loop 外壳里连软停止也推，第 4 步收掉。
            if _total_dur >= 60.0 or _has_broadcasting_phone(redis_clients.redis_client_user, self.user_id):
                spawn_push(apns_push_event(
                    redis_clients.redis_client_user, self.user_id, kind="turn_done",
                    title="Flops 已完成本轮",
                    body=f"耗时 {int(_total_dur)} 秒，可回到对话查看结果",
                    conversation_id=self.conversation_id,
                    extra={"duration_ms": int(_total_dur * 1000)},
                    dedup_ttl=120,
                ))
        if status is not RunStatus.DONE:
            return
        if self._direct_subagent_terminal_step:
            # Direct slash subagent runs MUST make 0 LLM calls, including Memory Steward.
            return
        if self.final_conversation is None or self.final_messages is None:
            return
        agent = self.agent
        if agent is None:
            return
        # last_run_id 是产品子类 FlopsSession（conversation_system/flops_session.py）的字段，
        # 框架基类 Session 类型上不可见。
        cast(Any, self.session).last_run_id = self.chat_run_id or ""
        agent.schedule_remember(self.session)

    @override
    async def emit(self, event: Any) -> None:
        """序列化边界（GAP-1）：框架事件对象 → SSE 字符串（``_event_to_wire``），已是
        字符串的帧透传；再落入框架 ``run.emit`` → coalescer → 订阅者。

        产品的 wire 形态收在这一处 —— 循环里 emit 事件对象即可，不必各处自己拼
        ``data: {...}\\n\\n``。harness 经 ``_FRAME_TAP`` 在此抓帧。

        终帧 ``LoopFinished`` 的 pending_input_count（待处理输入数）在此填 —— 它是
        产品字段，循环只管发对象。每帧后让出事件循环，订阅端逐帧取走不攒批。"""
        if isinstance(event, _ev.LoopFinished) and event.pending_input_count is None:
            try:
                _r = redis_clients.redis_client_user
                event.pending_input_count = (
                    send_queue_count(self.user_id, self.conversation_id)
                    if _r else 0
                )
            except Exception:
                event.pending_input_count = 0
        if isinstance(event, _ev.ToolResultDelta):
            try:
                await self._check_bound_agent_authorization()
            except PreflightError:
                # The framework still owns the in-flight tool task. Suppress
                # its deltas and let the final-result barrier reject the call.
                return
        if isinstance(event, _ev.ToolResult):
            await self._check_bound_agent_authorization()
        if isinstance(event, _ev.ToolResultDelta) and self.acc_partial is not None:
            _merge_tool_result_chunk_delta(self.acc_partial, event.delta)   # 打断时落库回看 + 完成时折叠的原始来源
        s = event if isinstance(event, str) else _event_to_wire(event)
        identity = getattr(self, "llm_call_identity", None)
        if isinstance(event, _ev.InteractionResolved):
            identity = tool_call_identity(self.chat_messages, [event.tool_call_id])
        s = scope_sse(s, identity)
        run_crypto = active_agent_run_crypto.get()
        if run_crypto is not None and run_crypto.run_id == self.run.id:
            if s not in (": ask-keepalive\n\n", ": safety-keepalive\n\n"):
                s = run_crypto.protect_frame(s)
        else:
            if self.session.meta.get("encrypted"):
                kc = (self.keys or {}).get("k_conv")
                if not isinstance(kc, (bytes, bytearray)) or len(kc) != 32:
                    raise RuntimeError(
                        "Refusing to emit frame into encrypted conversation without 32-byte K_conv"
                    )
                install_fn = getattr(self.run, "install_kconv_protection", None)
                if callable(install_fn) and getattr(self.run, "encrypt_kconv", None) is None:
                    install_fn(bytes(kc))
            if _FRAME_TAP is not None:
                _FRAME_TAP(s)
        await super().emit(s)
        await asyncio.sleep(0)

    def _derive_wire_tail_placeholder(self) -> bool:
        """续写口径（continue / reload 续跑）且会话**以未完的助手回复收尾**（框架
        ``Session.ends_with_open_reply``，伴随元消息不参与判定）→ 对 LLM 的 wire
        末尾补一条 ZWSP 合成 user（只进 wire 不落库）。排除 assistant.tool_calls
        在框架判据里：那是等工具结果的中间态，再注 ZWSP 会被夹进 tool 段尾巴，
        DeepSeek 会字面读成「用户发空消息」。"""
        internal_resume = bool(
            str((self.request_body or {}).get("internal_resume_run_id") or "").strip()
        )
        if not (self.continue_agent or internal_resume):
            return False
        return self.session is not None and self.session.ends_with_open_reply  # pyright: ignore[reportUnnecessaryComparison] —— 框架基类 self.session 构造后恒非 None，保留防御式判断不做控制流精简

    async def _assemble_run_context(self) -> None:
        """pre-loop 装配（原 server.generate_response 开场段）：标题/ZWSP 事实定格 →
        bound_agent 解析 → 上下文压缩（尺寸估算 / repair / 软硬上限排空）→ 入口
        drain。结果全部落 ``self.*``，本方法不发帧；历史投影到 build_request 时现算。"""
        request_id = self.request_id
        request_start_time = self.request_start_time
        conversation = self.session.meta
        await self._prepare_regenerate_anchor()
        # Directly admitted background runs load messages separately from meta.
        # Projection must validate the whole canonical history, including its receipt.
        conversation["messages"] = self.chat_messages

        # 「贡献」不是 API 概念：改名帧与续写口径的 wire 占位由本轮事实自推导 ——
        # 前者取框架 Session 的 renamed 事实，后者看请求形态 + 历史尾部。
        # 必须在入口 drain（会往尾部追加 task_event isMeta user）之前定格。
        self.stream_initial_title = (
            self.session.take_renamed() if self.session is not None else None  # pyright: ignore[reportUnnecessaryComparison] —— 框架基类 self.session 构造后恒非 None，保留防御式判断不做控制流精简
        )
        self.inject_zwsp_user_for_llm = self._derive_wire_tail_placeholder()

        # ── pre-loop 装配（原 chat_stream 内联段，随 emit 翻转收进 Runner）──────
        _r = redis_clients.redis_client_user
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
        main_model_for_compress = self._run_model()
        self.main_model_for_compress = main_model_for_compress
        # system 只建一次：run 开始按本步事实预建，量出尺寸给下面的压缩规划用，首步
        # _prepare_step 直接复用（以前这里为量尺寸另拼一整套、含若干 Redis 读）。
        _op, _sk, _eff, _online, _ = self._step_tool_facts()
        _sys_text = await self._build_system_prompt_content(_op, _sk, _eff, _online)
        self._prebuilt_system_prompt = (tuple(_op), tuple(_sk), _sys_text, self._identity_window_tokens())
        # to_thread：tools schema 估长含若干 Redis 读；repair 纯 CPU。均不卡事件循环。
        _tools_sizes = await asyncio.to_thread(
            _estimate_chat_tools_schema_l1_sizes, _r, self.user_id, conversation
        )
        self.tools_cc = _tools_sizes[0] if _tools_sizes else 0
        self.tools_tok = _tools_sizes[1] if _tools_sizes else None
        self.mark_timing("estimates_done")
        from . import context_policy
        await asyncio.to_thread(context_policy.ensure, self.user_id, self.conversation_id,
            conversation, main_model_for_compress, (self.primary_tok or 0) + (self.tools_tok or 0))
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
        if not await asyncio.to_thread(self._is_direct_subagent_run_pending):
            await self._await_compaction_pre_loop(conversation, main_model_for_compress)
            await self._schedule_compaction_pre_loop(conversation, main_model_for_compress)
        self.chat_messages = conversation.get("messages", self.chat_messages)
        _prep_st = conversation.get("context_projection_state_v1")
        _prep_proj = str(cast(Dict[str, Any], _prep_st).get("projection_id") or "") if isinstance(_prep_st, dict) else ""
        _prep_last = str(self.chat_messages[-1].get("_msg_id") or "") if self.chat_messages else ""
        self._context_prepared_sig: Optional[Tuple[int, str, str, str, int, int]] = (
            len(self.chat_messages), _prep_last, _prep_proj,
            main_model_for_compress, int(self.primary_tok or 0), int(self.tools_tok or 0),
        )

        # send_queue_trigger 自起 run：入场即弹待发队首作为本轮触发消息（无活跃 run
        # 时入队的搁浅消息由此消费 —— 「等一轮工作结束再发」的"没在工作就立刻发"半边）。
        if self.send_queue_trigger:
            _sq_msgs = self._pop_send_queue_head_as_trigger()
            for _sq in _sq_msgs:
                self.session.append(_sq)
                self._send_queue_trigger_consumed = True
            if _sq_msgs:
                renamed = self.session.take_renamed()
                if renamed is not None:
                    self.stream_initial_title = renamed
                    await self.runtime.patch_session_meta(
                        self.session, {"title": renamed}, keys=self.keys,
                    )
                try:
                    await self._sync_messages_and_touch()
                except Exception as _sq_e:
                    logger.warning(f"[{request_id}] send_queue_trigger 入场消费落库失败: {_sq_e}")
                for _sq in _sq_msgs:
                    if _sq.get("kind") == "task_event":
                        await self.emit(task_event_injection_sse(
                            _sq["task_event"], content=_sq.get("content"), arrival="trigger", msg_id=_sq.get("_msg_id"),
                        ))
                        continue
                    if _sq.get("isMeta"):
                        continue
                    try:
                        await self.emit(send_queue_trigger_sse(_sq))
                    except Exception:
                        pass
                logger.info(f"[{request_id}] {_time_offset(request_start_time)} send_queue_trigger 入场消费 1 条待发消息")

        # Drain 后台任务完成事件 → isMeta user 消息（conversation_system/task_events）。
        # Queue/SQLite reads and decryption stay off the event loop.
        if not self.resume_user_interaction:
            before_drain_len = len(self.chat_messages)
            drained = await asyncio.to_thread(
                _drain_pending_task_events_into_messages,
                self.user_id, self.conversation_id, self.chat_messages,
                arrival="trigger" if self.background_trigger else "injection",
            )
            if drained:
                await self._sync_messages_and_touch()
                await self._activate_protected_wait_events(drained)
                if (self.background_trigger and isinstance(self.context, ChatRequest)
                        and not self.context.background_event_anchor):
                    wait_event_ids = {
                        "task-event-" + str(event["notification_id"])
                        for event in drained
                        if event.get("kind") == "external_wait" and event.get("notification_id")
                    }
                    # An event can already be in history as a quiet card.
                    # Preserve its identity and arrival; attach the anchor to the reply.
                    if wait_event_ids:
                        from .message_list import MessageList
                        anchor_id = ""
                        if isinstance(self.chat_messages, MessageList):
                            hit = self.chat_messages.find_loaded_by_ids(wait_event_ids)
                            if hit is not None:
                                anchor_id = str(hit["_msg_id"])
                            elif self.chat_messages.is_windowed:
                                def _locate_latest_wait_anchor() -> str:
                                    from flops_agent.entities.session import MessageNotFound
                                    best_idx = -1
                                    best_id = ""
                                    for wid in wait_event_ids:
                                        try:
                                            pos = self.session.index_of(wid)
                                        except MessageNotFound:
                                            continue
                                        if pos > best_idx:
                                            best_idx = pos
                                            best_id = wid
                                    return best_id
                                anchor_id = await asyncio.to_thread(_locate_latest_wait_anchor)
                        else:
                            anchor_id = next((
                                str(message["_msg_id"]) for message in reversed(self.chat_messages)
                                if message.get("_msg_id") in wait_event_ids
                            ), "")
                        self.context.background_event_anchor = anchor_id
                if self.background_trigger or len(self.chat_messages) > before_drain_len:
                    # Read the durable card before rendering this run's response.
                    # The same card may already have been published before the wake.
                    await self.emit(_ev.ProductEvent(
                        "history_revision",
                        {
                            "type": "history_revision",
                            "conversation_id": self.conversation_id,
                            "before_output": True,
                        },
                        ensure_ascii=False,
                    ))

    async def _activate_protected_wait_events(self, events: List[Any]) -> None:
        """Record standard run ownership and upgrade run crypto for protected wait events."""
        protected_eids: List[str] = []
        for item in events:
            if not isinstance(item, dict):
                continue
            item_d = cast(Dict[str, Any], item)
            te = item_d.get("task_event") if isinstance(item_d.get("task_event"), dict) else item_d
            te_d = cast(Dict[str, Any], te)
            has_agent_protected = (
                (isinstance(te_d.get("notification_agent_ciphertext"), str)
                 and bool(te_d.get("notification_agent_ciphertext")))
                or (bool(te_d.get("notification_agent_id"))
                    and isinstance(te_d.get("notification_sealed"), dict)
                    and isinstance(te_d.get("notification_key_ciphertext"), str)
                    and bool(te_d.get("notification_key_ciphertext")))
            )
            if (te_d.get("kind") == "external_wait"
                    and has_agent_protected
                    and te_d.get("notification_id")):
                protected_eids.append(str(te_d["notification_id"]))
        if not protected_eids:
            return
        from subsystems.external_wait_system import data as xdata

        now = time.time()
        for eid in protected_eids:
            try:
                await asyncio.to_thread(xdata.record_standard_receipt_run, eid, self.chat_run_id, now)
            except Exception:
                logger.warning("Failed to record standard_run_id for receipt %s", eid)
        if active_agent_run_crypto.get() is not None:
            return
        keys = self.keys or {}
        if keys.get("k_conv") is not None:
            return
        auth = keys.get("bound_agent_authorization")
        k_agent = keys.get("k_agent")
        if not isinstance(auth, protected_reply.RunAuthorization) or not isinstance(k_agent, bytes):
            return
        candidate = AgentRunCrypto(auth, self.chat_run_id, k_agent, protected_eids[-1])
        if await asyncio.to_thread(candidate.authorized, redis_clients.redis_client_user):
            active_agent_run_crypto.set(candidate)
            if isinstance(keys, dict):
                keys["agent_run_crypto"] = candidate



    def _mark_reasoning_kind(self, message: Dict[str, Any]) -> None:
        """SIWC / Codex / OpenAI Responses 的 reasoning 通道仅为可展示摘要，覆盖正常收尾与打断快照。"""
        from agent.llm_system.model_identity import market_id_of

        if message.get("reasoning_content") and market_id_of(self.model_for_user or "").startswith(("siwc/", "codex/", "openai/", "gemini/", "anthropic/", "xingchiapi/")):
            message.setdefault("metadata", {})["reasoning_kind"] = "summary"

    def _assistant_with_reasoning(self, content: str, reasoning: str = "") -> Dict[str, Any]:
        # run_id 边界：标记这条 assistant 属于哪个 run（= chat_run_id = 前端 active_chat_v2_run_id）。
        # 前端据此在恢复时只 truncate「当前 active run 的未完成输出」、保留其它 run 的已落库内容
        # （如挂起轮的 assistant），解决续起后刷新/接流时本轮挂起前消息丢失的问题。
        #
        # reasoning 显式传参（不读 self 状态）：调用方分属两种上下文——run 正常收尾读
        # self.reasoning_text（框架已提交，含静默救回的提升结果），打断快照读
        # self.stream_acc.reasoning（活体，流未走完时 reasoning_text 可能还没提交）。
        # 两处口径不同，逼调用方显式传值好过这里悄悄读错一个。
        d: Dict[str, Any] = {"role": "assistant", "content": content or "", "run_id": self.chat_run_id}
        _rc = reasoning or ""
        if _rc.strip():
            d["reasoning_content"] = _rc
            _rs, _re = self.reasoning_started_ts, self.reasoning_ended_ts
            if _rs is not None and _re is not None and _re >= _rs:
                d["reasoning_seconds"] = round(_re - _rs, 2)
        self._mark_reasoning_kind(d)
        self._attach_background_event_anchor(d)
        _meta = self.last_call_meta
        if _meta:
            d.setdefault("metadata", {})["llm"] = _meta
        return d

    def _attach_background_event_anchor(self, reply: Dict[str, Any]) -> None:
        request = getattr(self, "context", None)
        if isinstance(request, ChatRequest) and request.background_event_anchor:
            reply.setdefault("metadata", {})["background_event_anchor"] = request.background_event_anchor

    @override
    async def notify_history_changed(self) -> None:
        """框架「历史变了」通知的产品 wire 实现：下发 history_revision 帧。

        产品粒度与框架默认不同（策略差异非缺口）：只有「流式中不可见」的持久化
        修订才广播（prepare 消费 `_history_revision` 标记并递增持久 seq，随会话
        落库），帧在落库成功后发。无待发修订时 no-op —— 框架基类每步递增的
        run 内 revision 不适用产品 wire（前端契约要的是跨 run 的持久 seq）。"""
        hr = getattr(self, "_pending_history_revision", None)
        self._pending_history_revision = None
        if hr:
            await self.emit(_ev.ProductEvent('history_revision', hr, ensure_ascii=False))

    def _deliver_durable_input(
        self,
        client_msg_id: str | None = None,
        *,
        arrival: str | None = None,
        expected_arrival: str | None = None,
    ) -> List[Dict[str, Any]]:
        """Move the oldest deliverable input (or the named one) into history.

        Only this conversation's single active run delivers, and the delivery
        transaction re-checks the input's state, so nothing is reserved here.
        Once delivered the input is history: run end, stop or hot-reload resume
        need no inbox bookkeeping. An input this run's key cannot read is left
        waiting for a key and the next one is tried (FIFO relaxed only there).
        A history conflict propagates; the input stays pending for the next run."""
        skipped: list[str] = []
        while True:
            item = durable_inbound.next_input(self.user_id, self.conversation_id,
                client_msg_id=client_msg_id, exclude=tuple(skipped))
            if item is None:
                return []
            messages = durable_input.deliver(item, session=self.session,
                key=(self.keys or {}).get("k_conv"), redis=redis_clients.redis_client_user,
                run_id=self.chat_run_id, arrival=arrival, expected_arrival=expected_arrival)
            notify = emitters.conversation_history_changed
            if notify is not None and any(m.get("role") == "user" and not m.get("isMeta") for m in messages):
                # Delivery committed the input and its receipt in one transaction.
                # Invalidate history even if the chat subscriber missed this run.
                self._notify_delivered_input(notify)
            if messages and getattr(self, "_thinking_selection", None) is not None:
                # This input was admitted transactionally for this run. A queued
                # choice takes effect now, not when some later UI value changes.
                fields: Dict[str, Any] = messages[0].get("metadata") or {}
                selection = run_thinking.ThinkingSelection.load(fields.get(run_thinking.FIELD))
                if selection is None or selection.input_id != item["client_msg_id"]:
                    selection = run_thinking.capture(
                        get_conversation_model(self.user_id, self.session.meta), fields,
                        input_id=item["client_msg_id"], user_id=self.user_id,
                    )
                if not selection.model and durable_inbound.is_direct_subagent_payload(messages[0]):
                    self._thinking_selection = selection
                    self.thinking_strength_request = selection.requested
                    self.model_for_user = selection.model
                else:
                    self._select_thinking(selection)
            if messages:
                return messages
            if client_msg_id is not None:
                return []
            skipped.append(item['client_msg_id'])

    def _notify_delivered_input(
        self, notify: Callable[[str, str], Awaitable[None]],
    ) -> None:
        async def publish() -> None:
            try:
                await notify(self.user_id, self.conversation_id)
            except Exception:
                logger.warning("Unable to publish committed conversation history invalidation")

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.create_task(publish())

    def _pop_send_queue_head_as_trigger(self) -> List[Dict[str, Any]]:
        return self._deliver_durable_input(arrival="trigger")

    @override
    def append_arrivals(self, arrived: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        out = self._land_arrivals(arrived)
        self._step_arrivals.extend(out)
        return out

    def _land_arrivals(self, arrived: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Resolve durable references at synchronous ``append_arrivals`` boundaries.

        Note: ``Runner.append_arrivals`` is a synchronous framework hook, so
        synchronous hook call sites cannot ``await`` the async session I/O lane
        without breaking subclass compatibility; async callers (e.g.
        ``_turn_end``) should use :meth:`_land_arrivals_async`.
        """
        out: List[Dict[str, Any]] = []
        for message in arrived:
            durable_id = message.get("_durable_input_id")
            if durable_id:
                # Flush the preceding tool step before admitting input at its exact tail.
                # The admission itself and its receipt share a single SQLite transaction.
                _kernel_sync_session(self.runtime.database, self.session, keys=self.keys)  # pyright: ignore[reportArgumentType] -- production runtime always has a database
                delivered = self._deliver_durable_input(str(durable_id), expected_arrival="injection")
                out.extend(super().append_arrivals(delivered))
            else:
                out.extend(super().append_arrivals([message]))
        return out

    async def _land_arrivals_async(self, arrived: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Async counterpart for ``_turn_end``: flushes via Runtime's serialized,
        cancel-shielded session I/O lane before admitting durable input."""
        out: List[Dict[str, Any]] = []
        for message in arrived:
            durable_id = message.get("_durable_input_id")
            if durable_id:
                await self.runtime.persist_session_delta(self.session, keys=self.keys)
                delivered = self._deliver_durable_input(str(durable_id), expected_arrival="injection")
                out.extend(super().append_arrivals(delivered))
            else:
                out.extend(super().append_arrivals([message]))
        return out

    async def _prepare_step(self) -> None:
        """步顶产品态刷新（inline 14225-14293 + 14493-14556 等价）。"""
        self.model_for_user = self._run_model()
        # 每步计时复位（inline 14244-14252）
        self._ts_await_marked = False
        self._ts_first_chunk_marked = False
        self._ts_text_chunk_marked = False
        self._ts_thinking_chunk_marked = False
        self._ts_substantive_marked = False
        self._ts_step_end_marked = False
        for _k in ("first_stream_chunk", "first_thinking_chunk", "first_text_chunk",
                   "llm_call_await_start", "step_end"):
            self.step_timings.pop(_k, None)
        self.timings_stream = None
        self._timing_stream_emitted = False
        # 每步文本/思考累积复位（inline 14644-14648）
        self._reset_stream_state()
        self._step_retry_count = self._empty_completion_count = self._attempt_serial = 0
        self._context_overflow_recovery_attempted = False
        self._context_overflow_recovery_status = ""
        self._context_overflow_compaction_outcome = ""
        self._step_failed_attempts = []
        self._active_tool_index = None
        # 会话级字段刷新 + 可用工具（inline 14254-14293）
        try:
            self._refresh_meta_from_database()
        except Exception as e:
            logger.warning(f"[{self.request_id}] {_time_offset(self.request_start_time)} 重新加载对话状态失败: {e}")
        _op, _sk, _eff, _online, _online_rn = self._step_tool_facts()
        self.available_tools = self.visible_tools()   # 框架可见推导 + 产品能力标签（见 available_capabilities）
        self._opened_packages = _op
        self._skill_overlay = _sk
        # 步顶 tool_domains：挂起重入（before_step 内）要用；每个 slot 再各自刷新
        self.tool_domains_current = ["/tools"] + list(_eff)
        # system：run 开始已按同样事实预建过一份（_assemble_run_context 量尺寸用），首步直接复用；
        # 事实（已开包 / 技能 overlay）变了或已用过则重建。
        _pre = self._prebuilt_system_prompt
        self._prebuilt_system_prompt = None
        if (_pre is not None and _pre[0] == tuple(_op) and _pre[1] == tuple(_sk)
                and _pre[3] == self._identity_window_tokens()):
            _sys_content = _pre[2]
        else:
            _sys_content = await self._build_system_prompt_content(_op, _sk, _eff, _online)
        if _SYSTEM_TAP is not None:
            _SYSTEM_TAP(_sys_content)
        self._step_system_content = _sys_content

    def _step_tool_facts(self) -> Tuple[List[str], List[str], List[str], List[Dict[str, Any]], List[Dict[str, Any]]]:
        """本步工具事实：(已开包, 技能 overlay, 有效工具域, 在线执行端, 在线资源节点)。
        _prepare_step 与 run 开始的预建共用，保证两处看的是同一组事实。"""
        _op = list(self.session.opened_packages)      # 框架维护的会话状态（开关包工具改它并落盘）
        _sk = list(self.session.overlay_packages)     # 技能激活叠加的包（FlopsSession 映射到 skill_tool_package_overlay）
        _eff = list(self.session.effective_packages)
        _online = _list_online_local_executors(self.user_id)
        _online_rn = _list_online_resource_nodes(self.user_id)
        self._online_executors, self._online_resource_nodes = _online, _online_rn   # 供 available_capabilities
        return _op, _sk, _eff, _online, _online_rn

    async def _build_system_prompt_content(
        self, _op: List[str], _sk: List[str], _eff: List[str], _online: List[Dict[str, Any]],
    ) -> str:
        """取材料 → 读人设与记忆 → build_system_prompt，并量尺寸（primary_cc / primary_tok）。
        run 内 system 的唯一建造入口：_assemble_run_context 开始建一次（量尺寸给压缩规划、
        首步复用），之后每步 _prepare_step 重建。慢的都在这里（Redis 读，实测约 3.5 ms），
        build_system_prompt 本身是纯拼装。"""
        # 单条 system + 投影（inline 14493-14556）
        _pkg_catalog = get_available_domains()
        _opened_prompts = get_opened_package_prompts(_eff)
        _skill_cat_raw = self.session.meta.get("skill_catalog")
        _skill_cat = cast(List[Any], _skill_cat_raw) if isinstance(_skill_cat_raw, list) else []
        _active_meta_raw = self.session.meta.get("active_skill_meta")
        _active_meta = cast(Dict[str, Any], _active_meta_raw) if isinstance(_active_meta_raw, dict) else {}
        _active_prompt = str(self.session.meta.get("active_skill_prompt") or "")
        _cc_rt_raw = self.session.meta.get("client_context")
        _cc_rt: Optional[Dict[str, Any]] = (
            cast(Dict[str, Any], _cc_rt_raw) if isinstance(_cc_rt_raw, dict) and _cc_rt_raw else None
        )
        _sess_dev = _session_default_device_id_for_prompt(self.session.meta, _online)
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
        _baid = str(self.session.meta.get("bound_agent_id") or "").strip() or self.bound_agent
        self._pkg_catalog, self._opened_prompts, self._runtime_ctx = _pkg_catalog, _opened_prompts, _runtime
        # 记忆去重参照 = 去掉人设与记忆的 system —— 与实际注入的平台各段是同一份，不另拼。
        _mem_ref = self.build_system_prompt("", "").strip()
        # 身份组装走框架形状：Runner 从 Agent **读**文本，再由可覆写的 build_system_prompt
        # 组织成 system。人设 = FlopsAgent.persona（SOUL 按绑定 agent 动态读）；记忆 =
        # Memory seam（reference_text 是产品去重参照，框架签名无此槽，故直调 seam）；
        # 平台各段（规则/工具包/技能/运行时上下文…）的输入每步变，挂到 self 供 build_system_prompt 取用。
        # 字节与 prompts.build_chat_system_prompt_content 逐字相同（golden system 锁）。
        from .flops_memory import FlopsAgent, FlopsMemory   # 延迟：flops_memory 反向 import 本模块
        _agent = self.agent
        if not isinstance(_agent, FlopsAgent):             # 兜底（生产装配恒挂 FlopsAgent）
            _agent = FlopsAgent(memory=FlopsMemory())
        # 人设 / 记忆注入上限按**本步实际要用的模型**的窗口等比（与压缩预算同一解析器，窗口
        # 未知时同取其兜底值）；system 每步重建，切换模型后下一步即按新窗口注入。
        _window = self._identity_window_tokens()
        _agent_soul = await _agent.persona(self.session, query=self.query, agent_id=_baid, window_tokens=_window)
        _mem = _agent.memory
        # 记忆段 run 内定格：首次建造读一次（去重 + 裁剪后的最终文本，空串也算），之后逐字复用，
        # 后台更新 / 去重参照 / 模型窗口变化都不改它。授权前提（绑定 agent / record / K_agent）每次
        # 重核：变了不用旧文本，按当前身份与权限现读（撤权 / 缺钥时现读本就只给空串或降级文案）再定格。
        _binding_rev = str((self.session.meta or {}).get("agent_binding_revision") or "").strip()
        if not _binding_rev and redis_clients.redis_client_user is not None and self.user_id and self.conversation_id:
            try:
                _raw_cm = redis_clients.redis_client_user.get(f"conversation:{self.user_id}:{self.conversation_id}")
                if _raw_cm:
                    _cm: Any = json.loads(_raw_cm.decode("utf-8") if isinstance(_raw_cm, bytes) else str(_raw_cm))
                    if isinstance(_cm, dict):
                        _binding_rev = str(cast(Dict[str, Any], _cm).get("agent_binding_revision") or "").strip()
                        if _binding_rev and self.session.meta is not None:  # pyright: ignore[reportUnnecessaryComparison]
                            self.session.meta["agent_binding_revision"] = _binding_rev
            except Exception:
                pass
        _access = run_memory_snapshot.current_access(
            redis_clients.redis_client_user, self.user_id, _baid, binding_revision=_binding_rev,
        )
        _frozen: Optional[run_memory_snapshot.FrozenMemory] = getattr(self, "_memory_snapshot", None)
        if _frozen is not None and _frozen.access == _access:
            _mem_sec = _frozen.text
        else:
            if _frozen is not None:
                self._note_memory_snapshot_fallback("access_changed")
            if isinstance(_mem, FlopsMemory):
                _mem_sec = await _mem.recall(
                    self.session, query=self.query, agent_id=_baid, reference_text=_mem_ref,
                    window_tokens=_window,
                )
            else:
                _mem_sec = get_agent_memory_system_section_text(
                    redis_clients.redis_client_user, self.user_id, _baid, extra_reference_text=_mem_ref,
                    window_tokens=_window,
                )
            self._memory_snapshot = run_memory_snapshot.FrozenMemory(_access, _mem_sec)
        _sys_content = self.build_system_prompt(_agent_soul, _mem_sec)
        self.primary_cc = len(_sys_content)
        self.primary_tok = estimate_tokens(_sys_content)
        return _sys_content

    def _identity_window_tokens(self) -> int:
        """人设 / 记忆注入按哪个窗口等比：本步模型（_run_model：思考档位选定的模型优先，否则会话模型）
        经 compress.model_max_input_tokens_for —— 与压缩阈值同一个预算解析器；窗口查不到时它返回
        FLOPS_RING_MODEL_MAX_INPUT_TOKENS_DEFAULT（默认 200K）兜底，两边口径一致。"""
        return max(1, int(model_max_input_tokens_for(self._run_model() or None)))

    async def prepare_compaction_overhead(self, main_model: str) -> Tuple[str, List[Any]]:
        """供手动压缩编排复用 Runner 的唯一 system 与可见工具计量入口。"""
        self.model_for_user = main_model
        self.main_model_for_compress = main_model
        op, sk, eff, online, _ = self._step_tool_facts()
        sys_content = await self._build_system_prompt_content(op, sk, eff, online)
        self._step_system_content = sys_content
        self.available_tools = self.visible_tools()
        tools_list = self._model_tools()
        tools_json = json.dumps(tools_list, ensure_ascii=False, separators=(",", ":"))
        self.tools_cc = len(tools_json)
        self.tools_tok = estimate_tokens(tools_json)
        return sys_content, tools_list

    @override
    def available_capabilities(self) -> Set[str]:
        """Flops 此刻的能力标签：执行端 / 资源节点能力位 + executor:online / executor:known /
        resource_node:online / model:vision（见 tools.chat_toolset.flops_capabilities）。
        在线列表由 _step_tool_facts 每步刷新。"""
        return flops_capabilities(
            getattr(self, "_online_executors", []) or [], getattr(self, "_online_resource_nodes", []) or [],
            user_id=self.user_id, model_id=self.model_for_user,
        )

    @override
    def visible_tools(self) -> List[Dict[str, Any]]:
        """框架可见推导之上只做一件产品事：按执行端能力裁 local_exec_command 的 conda / WSL 字段。"""
        return project_tools_for_caps(super().visible_tools(), getattr(self, "_online_executors", []) or [])

    @override
    def build_system_prompt(self, agent_soul: str, agent_memory: str) -> str:
        """Flops 的 system 组织（框架 Runner.build_system_prompt 覆写）—— 各段平铺。

        连接约定与框架默认一致：每段 strip、空段跳过、段间空一行。2026-09-07 规范化前
        各段接缝是 2~5 个换行不等（历史攒出来的），规范化只动空行、不动内容；golden
        的 *.system.txt 随之重录。run 外的预览/估算路径（prompts.build_chat_system_platform_tail /
        build_chat_system_prompt_content）须与本函数同序同拼法。

        **纯函数，不做 I/O**：慢的都在取材料那层（persona/recall 的 Redis 读、_prepare_step
        取目录与在线执行端，实测每步合计约 3.5 ms），本函数只拼字符串（约 0.1 ms），
        所以可以被调两次（去重参照 + 真拼）。往段里加东西别顺手塞数据库查询。
        """
        system_prompt: List[str] = []

        # 人设：FlopsAgent.persona 给的【用户 SOUL】段 + 身份衔接句。SOUL 按会话绑定 agent
        # 从 agent:{uid}:{aid} 动态读（与记忆同库）；用户没写时是默认人设。
        system_prompt.append(agent_soul)

        # 记忆：FlopsMemory.recall 给的记忆段 = 长期 MEMORY + 近期 MEMORY_RECENT，已与下面
        # 平台各段去重。没记忆时为空串；加密 agent 缺 K_agent 时是降级文案。
        system_prompt.append(agent_memory)

        # 平台身份与规则（含术语表）：Flops 是什么、行事原则。静态，与会话无关。
        platform_rules = format_platform_rules(self._pkg_catalog, glossary=self._runtime_ctx.get("glossary"))
        system_prompt.append(platform_rules)

        # 工具包目录：有哪些包、哪些已打开。
        tool_package_guide = format_tool_packages(self._pkg_catalog, self._runtime_ctx.get("opened_tool_packages"))
        system_prompt.append(tool_package_guide)

        # 执行端技能：各在线执行端的 workspace_skills。没有在线执行端时为空串、整段不出现。
        executor_skills = format_executor_skills(self._runtime_ctx.get("online_executors"))
        system_prompt.append(executor_skills)

        # 运行时上下文：日期、设备、开着的包、技能 overlay 等只读事实，固定标题起头。
        runtime_context = RUNTIME_CONTEXT_HEADING + format_runtime_context(
            self._runtime_ctx, opened_package_prompts=self._opened_prompts,
        )
        system_prompt.append(runtime_context)

        # 激活技能（旧版兼容）：老会话 Redis 里残留的 active_skill_prompt；新逻辑走对话内元用户消息。
        active_skill = format_active_skill(self._runtime_ctx.get("active_skill_prompt"))
        system_prompt.append(active_skill)

        # 输出格式约定：常驻聊天附件/图片/防混 FlowDoc 规则；basic/subagent 任一有效打开时同段追加代码引用格式。
        output_format_rules = format_output_format_rules(
            self._runtime_ctx.get("opened_tool_packages"),
            self._runtime_ctx.get("skill_tool_package_overlay"),
        )
        system_prompt.append(output_format_rules)

        # 回复风格：谈吐要求，固定收尾。
        system_prompt.append(REPLY_STYLE_SECTION)

        # 每步重建 system 时顺手保留纯数字分层；供最终 wire shadow telemetry
        # 使用，不保存任何 prompt 原文。段间 join 的空行属于 wire overhead，统一在
        # 最终 wire 计数处结算，避免把它任意归属到某个业务段。
        self._step_system_token_layers = {
            "soul": estimate_tokens(agent_soul),
            "memory": estimate_tokens(agent_memory),
            "platform": (
                estimate_tokens(platform_rules)
                + estimate_tokens(tool_package_guide)
                + estimate_tokens(output_format_rules)
                + estimate_tokens(REPLY_STYLE_SECTION)
            ),
            "runtime": estimate_tokens(runtime_context),
            "skills": estimate_tokens(executor_skills) + estimate_tokens(active_skill),
        }

        return "\n\n".join(part.strip() for part in system_prompt if part.strip())

    @override
    async def prepare_dispatch(self, tool_calls: List[Any]) -> List[Any]:
        """dispatch 改写 + pre-dispatch save（框架 prepare_dispatch 覆写；inline
        15266-15390 等价）：静默开包 / invoke_skill 前后插，写回 assistant 轮 +
        pending_tool_calls hash。"""
        self._active_tool_index = None
        self.pending_agent_vision_attachments = []
        self.pending_skill_user_injections = []
        tcd: List[Dict[str, Any]]
        if self.resume_dispatch_only_this_step:
            _asst_for_resume = cast(Dict[str, Any], self.assistant_msg) if self.assistant_msg else {}
            tcd = list(_asst_for_resume.get("tool_calls") or [])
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
            if tcd and redis_clients.redis_client_user:
                try:
                    self._refresh_meta_from_database()
                except Exception:
                    pass
                _auto_prefix = _compute_auto_open_tool_packages_prefix_plan(tcd, self.session.meta)
                if _auto_prefix:
                    tcd = [{
                        "id": f"call_{uuid.uuid4().hex[:12]}_flops_auto_open",
                        "type": "function",
                        "function": {
                            "name": "open_tool_packages",
                            "arguments": json.dumps({"package_paths": _auto_prefix}, ensure_ascii=False),
                        },
                    }] + tcd
                tcd = _merge_silent_on_executor_basic_for_invoke_skill_tool_calls(tcd, self.session.meta)
            self.tool_calls_dict = tcd
            # 注入结果回写 assistant 轮（build_assistant_message 已 append）。
            # 仅工具步：纯文本步（tcd 空）既不该给正文轮挂空 tool_calls，也不该
            # 预存 —— 预存的 kernel 形态尾条会让收尾 drop+land 后等长、跌落全量
            # 重写（大会话 8s 税，2026-07-24 修）。派发前落库的本义是工具在途的
            # 崩溃安全，文本步没有在途工具。
            _asst = self.chat_messages[-1] if self.chat_messages else {}
            if tcd and isinstance(_asst, dict) and _asst.get("role") == "assistant":  # pyright: ignore[reportUnnecessaryIsInstance] —— chat_messages 源自 Redis/JSON 落库回读，元素形状不受静态类型保证
                _asst["tool_calls"] = tcd
                self.assistant_msg = _asst
        def _td_to_namespace(_td: Dict[str, Any]) -> SimpleNamespace:
            _fn: Dict[str, Any] = _td.get("function") or {}
            return SimpleNamespace(
                id=_td.get("id"), type=_td.get("type", "function"),
                function=SimpleNamespace(
                    name=_fn.get("name") or "",
                    arguments=_fn.get("arguments") or "{}",
                ),
            )
        return [_td_to_namespace(_td) for _td in self.tool_calls_dict]

    @override
    async def before_dispatch(self) -> None:
        """派发前落库（框架 before_dispatch 覆写）：框架细粒度 persist（本步新增的
        assistant-with-tool_calls 轮已由 build_reply 追加，此刻是纯尾部追加，走
        `_sync_messages_and_touch` 即可）。续派步 / 桥接步
        （resume_dispatch_only_this_step）不落：尾条要么是从存储里读出来的，要么是
        本步凭空注入、不该预存的合成轮。派发登记本身归框架（record_dispatches）。"""
        if self.resume_dispatch_only_this_step:
            self.llm_call_identity = tool_call_identity(
                self.chat_messages, [call.id for call in self.tool_calls],
            )
        if self.resume_dispatch_only_this_step or not self.tool_calls_dict:
            return
        if not (self.chat_run_id and redis_clients.redis_client_user):
            return
        try:
            await self._sync_messages_and_touch()
        except Exception as _e:
            logger.warning(
                f"[{self.request_id}] {_time_offset(self.request_start_time)} "
                f"pre-dispatch save failed: {_e}"
            )

    def _stage_tool_slot(self, i: int) -> None:
        """per-slot staging（inline 15438-15528 等价）。"""
        try:
            self._refresh_meta_from_database()
        except Exception:
            pass
        self.tool_domains_current = ["/tools"] + list(self.session.effective_packages)
        tcd = self.tool_calls_dict or []
        _td: Dict[str, Any] = tcd[i] if i < len(tcd) else {"function": {}}
        _slot_fn: Dict[str, Any] = _td.get("function") or {}
        tool_name = _slot_fn.get("name") or ""
        tool_args = _slot_fn.get("arguments")
        tool_args_text = tool_args if isinstance(tool_args, str) else json.dumps(tool_args, ensure_ascii=False)
        # 参数解析 + 「裸值补引号」修复 + 失败分类都归框架（tools.schema.parse_tool_arguments）。
        _parsed = parse_tool_arguments(tool_args)
        parsed_tool_args: Dict[str, Any] = _parsed.arguments
        # ``__`` 前缀键是**服务端内部标志**（如 __double_check_approved = 用户已放行敏感命令、
        # __resume_no_new_request = 挂起续起），只该由服务端在用户批准后注入
        # （见本文件 _reexec_with_approval 与 interrupt_helpers 的 sensitive_review 续起，
        # 那两处直接调 execute_tool，不经 staging）。模型能自带就等于自批准，
        # server.py 的几处 gate 全部失效 —— 入口处一律剥掉。
        parsed_tool_args, _stripped_keys = _strip_model_internal_args(parsed_tool_args, tool_name)
        self.stripped_internal_args = _stripped_keys
        if _stripped_keys:
            # 就地改 tool_calls_dict[i]（先例：_flowdoc_coerce_write_to_read_if_gate_blocked），
            # 让 transcript / 落库 / 重放看到的是剥离后的参数，而不是模型原样。
            # _slot_fn 就是 _td["function"]（缺省态下是游离的空 dict，写入无害）。
            _stripped_args_text = json.dumps(parsed_tool_args, ensure_ascii=False)
            _slot_fn["arguments"] = _stripped_args_text
            # tool_args_text 也要跟着换：on_tool_executing 的 tool_start SSE 帧发的是它，
            # 不换就等于「客户端看到的参数」与「实际执行的参数」不一致，而且模型自带的
            # __double_check_approved 会被原样回显给客户端。
            tool_args_text = _stripped_args_text
        _malformed = not _parsed.ok
        _fail_kind = _parsed.fail_kind
        _parse_err = _parsed.error
        self.tool_name = tool_name
        self.slot_index = i
        self.parsed_tool_args = parsed_tool_args
        self.flops_authorization = (self.flops_auth or "").strip() or None
        self.tool_args_malformed = _malformed
        self.tool_args_fail_kind = _fail_kind
        self.tool_args_parse_err = _parse_err
        self.tool_args_text = tool_args_text

    @override
    async def on_step_end(self) -> None:
        """tool 步收尾（框架 on_step_end 覆写；inline 16136-16263 等价）：注入
        isMeta user、边界 drain、逐步保存 + history_revision 帧、pending_tool_calls
        清理、"思考中"帧、run 进度清零。纯文本步（无工具）不进。"""
        self.had_tools = bool(self.tool_calls)
        if not self.had_tools:
            return
        if self._ref_auto_open_step_active or self._direct_subagent_step_active or self._slash_skill_step_active:
            _was_direct = self._direct_subagent_step_active
            _was_slash_skill = self._slash_skill_step_active
            self._ref_auto_open_step_active = False
            self._direct_subagent_step_active = False
            self._slash_skill_step_active = False
            _started_at = (
                self._direct_subagent_started_at
                if _was_direct
                else (self._slash_skill_started_at if _was_slash_skill else self._ref_auto_open_started_at)
            )
            self._ref_auto_open_started_at = None
            self._direct_subagent_started_at = None
            self._slash_skill_started_at = None
            _raw_prog_meta: Any = self.last_call_meta
            _prog_meta: Optional[Dict[str, Any]] = (
                cast(Dict[str, Any], _raw_prog_meta) if isinstance(_raw_prog_meta, dict) else None
            )
            if _prog_meta is not None:
                if _started_at is not None:
                    _prog_meta["duration_ms"] = max(0, int(round((time.time() - _started_at) * 1000)))
                _raw_asst: Any = self.assistant_msg
                if isinstance(_raw_asst, dict):
                    _asst_dict = cast(Dict[str, Any], _raw_asst)
                    _asst_meta = _asst_dict.get("metadata")
                    if not isinstance(_asst_meta, dict):
                        _asst_meta = {}
                        _asst_dict["metadata"] = _asst_meta
                    cast(Dict[str, Any], _asst_meta)["llm"] = dict(_prog_meta)
                if self.llm_call_identity:
                    await self.emit(_ev.ProductEvent("llm_call_end", {
                        "type": "llm_call_end",
                        "metadata": {"llm": dict(_prog_meta)},
                    }))
        self.tool_calls_dict = []
        self.last_call_meta = None
        self._active_tool_index = None
        for _skill_inj in self.pending_skill_user_injections or []:
            _meta_user = {"role": "user", "content": _skill_inj, "isMeta": True}
            self.chat_messages.append(_meta_user)
        if self.pending_agent_vision_attachments:
            _pending_vision, self.pending_agent_vision_attachments = self.pending_agent_vision_attachments, []
            try:
                _vmsg = _build_agent_vision_inject_user_message(_pending_vision)
                if any(isinstance(p, dict) and cast(Dict[str, Any], p).get("type") == "image_url" for p in cast(List[Any], _vmsg.get("content") or [])):
                    self.chat_messages.append(_vmsg)
            except Exception as _vision_inj_err:
                logger.warning(
                    f"[{self.request_id}] {_time_offset(self.request_start_time)} "
                    f"agent_vision isMeta user 注入失败: {_vision_inj_err}"
                )
        # 后台任务事件与穿插条都由框架在间隔点投递（``FlopsInbox.poll`` → run_step →
        # append_arrivals 落历史）。这里只按种类分开发帧：产品 wire 上它们是
        # task_event 与 user_injection 两种帧，且帧在落库之后发。
        _arrivals = self._step_arrivals
        self._step_arrivals = []
        _drained_te = [
            m for m in _arrivals
            if m.get("kind") == "task_event" and isinstance(m.get("task_event"), dict)
        ]
        _drained_inj = [m for m in _arrivals if m.get("kind") != "task_event" and not m.get("isMeta")]
        _hr: Optional[Dict[str, Any]] = None
        _save_ok = False

        async def _do_save() -> None:
            # 统一走框架同会话 I/O 通道（下线程 + 串行 + 取消保护），避免与
            # 取消结算 / 挂起标记 / 并发 meta patch 交错写库。
            await self.runtime.persist_session_delta(self.session, keys=self.keys)
            _meta_fields: Dict[str, Any] = {"updated_at": datetime.now(timezone.utc).isoformat()}
            if "history_revision_seq" in self.session.meta:
                _meta_fields["history_revision_seq"] = self.session.meta["history_revision_seq"]
            await self.runtime.patch_session_meta(self.session, _meta_fields)

        try:
            _hr = _prepare_history_revision_sse_after_tool_step_save(self.conversation_id, self.session.meta)
            await _do_save()
            _save_ok = True
            self.settle_dispatches()
        except Exception as e:
            logger.error(f"[{self.request_id}] {_time_offset(self.request_start_time)} 保存步骤到 Redis 失败: {e}")
            # 重试同一组窄写原语（不再像旧胖 save 那样整条记录重新 load+覆盖——那条路径
            # 会把 cowriter_layout 等"运行期快照"字段写回去，正是"布局跑完一轮就回退"
            # 的成因之一，_finish_run 迁移时已经踩过这个坑并排除了 LAYOUT_META_FIELDS）。
            try:
                await _do_save()
                _save_ok = True
                self.settle_dispatches()
            except Exception:
                pass
        if _save_ok:
            await self._publish_context_usage(persist=True)
        if _save_ok:
            if _drained_te:
                await self._activate_protected_wait_events(_drained_te)
            for _te in _drained_te:
                await self.emit(task_event_injection_sse(
                    _te["task_event"], content=_te.get("content"), msg_id=_te.get("_msg_id"),
                ))
        for _inj in _drained_inj:
            await self.emit(_ev.ProductEvent('user_injection', {
                'type': 'user_injection', 'content': _inj.get('content'),
                'arrival': 'injection', 'metadata': _inj.get('metadata'),
                '_msg_id': _inj.get('_msg_id'),
                'client_msg_id': cast(Dict[str, Any], _inj['metadata']).get('client_msg_id') if isinstance(_inj.get('metadata'), dict) else None,
            }, ensure_ascii=False))
        if _save_ok and _hr:
            self._pending_history_revision = _hr
            await self.notify_history_changed()
        # step_complete 之前补一帧"思考中"（inline 16269：刷新后仍见思考态）；
        # 直调 subagent 终结步不进 LLM，不补思考帧。
        if not self._direct_subagent_terminal_step:
            await self.emit(_ev.ReasoningDelta(phase="start"))
        # 真实进展 → 清零 resume_count，避免长会话被自动 resume 上限误杀（inline 17454）
        _run_store = self.runtime.run_store
        if self.chat_run_id and isinstance(_run_store, ChatV2RunStore):
            try:
                _run_store.note_progress(self.chat_run_id)
            except Exception:
                pass

    async def _sync_messages_and_touch(self) -> None:
        """本步改动限定在 ``self.chat_messages`` **数组尾部**（纯追加，或框架
        ``sync_session`` 能处理的等长换尾/截断）时的落库路径：框架细粒度
        ``persist_session_delta``（同会话串行 + 取消期间等待线程写完，防止取消结算
        与在途线程同时改写 ``MessageList`` / 存储）+ 与 ``_publish_context_usage``
        合并为单次 ``patch_session_meta`` 写入 ``updated_at`` 与快照。
        """
        await self.runtime.persist_session_delta(self.session, keys=self.keys)
        now_iso = datetime.now(timezone.utc).isoformat()
        persisted = await self._publish_context_usage(persist=True, extra_meta={"updated_at": now_iso})
        if not persisted:
            await self.runtime.patch_session_meta(self.session, {"updated_at": now_iso})

    def _refresh_meta_from_database(self) -> None:
        """只读刷新 ``self.session.meta``：把 database 上已有的非 messages
        字段合并进来，让本步后续逻辑读到并发写者刚写的值（如 `opened_tool_packages`）。

        细粒度协议下这是纯读——旧的 `ConversationStore.merge_meta` 之所以必须在每次
        `save()` 前调用，是为了不让整个 dict 的全量覆盖写用陈旧内存快照擦掉并发写者
        刚写的字段；`patch_meta` 本身只写指定字段、不做全量覆盖，不再需要这层防御，
        但"步中读到最新值"这个需求还在，所以保留读刷新，去掉写前防御的语义。
        与 `_finish_run` 的"收尾 meta 对齐"同一种读法，区别只是触发时机。
        """
        _meta_now = self.runtime.database.load_meta(  # pyright: ignore[reportOptionalMemberAccess] —— runtime.database 生产环境恒配置，Optional 仅为框架测试用最简参考态
            self.conversation_id, owner_id=self.user_id,
        ) or {}
        apply_compaction_snapshot(self.session.meta, _meta_now)
        for _k, _v in _meta_now.items():
            # 摘要指针和归档必须一起刷新，否则后台新摘要会被当成悬空指针清掉。
            if _k not in ("messages", "context_summaries", "active_context_summary_id", "context_projection_state_v1"):
                self.session.meta[_k] = _v

    async def _persist_suspend_truncation(self, suspend_tool_call_id: str) -> None:
        """挂起落库：截断挂起 tool_call 之后未执行的同批 tool_calls（避免 wire 悬空被误读为
        「已取消」，逻辑在框架 `Session.truncate_tool_calls_after`），再把改动同步进存储。

        截断点可能落在一条**已经存过**的历史消息上（本步已经执行过若干个 tool_call、其结果
        已经追加在这条 assistant 消息之后——这时挂起的不是这批调用里的第一个）。这种情况下
        `sync_session` 的"变长→整段追加尾巴"三态 diff 看不到中段原地改，必须显式
        `replace_message` 重写那一条；`sync_session` 只负责处理它之后真正新增的尾部
        （本步已执行完的 tool 结果消息）。截断点若正好是本步新增的（未曾存过），
        `replace_message` 与 `sync_session` 都会碰到它，后者按最终内容整体重写，等价。
        """
        changed_idx = self.session.truncate_tool_calls_after(suspend_tool_call_id)
        if changed_idx is not None:
            msg = self.session.messages[changed_idx]
            # 清掉这条 assistant 上可能残留的旧 tool_calls 密文——否则落库时
            # encrypt_message_for_storage 判「密文 canonical、丢弃明文」，会把我们刚截断的明文
            # tool_calls 丢掉、保留旧密文，导致挂起的 tool_call 落库丢失；续起时该 tool_call 不在
            # messages 里 → apply_resume 认定无可续 → agent 卡死不继续（点允许后一直「提交中」根因）。
            msg.pop("tool_calls_ciphertext", None)
            await self.runtime.replace_session_message(self.session, changed_idx, keys=self.keys)
        await self._sync_messages_and_touch()

    async def _finish_run(self) -> None:
        """run 收尾（inline 16335-16554 等价，steward 由 finalize 钩子接）。"""
        # 读框架已提交的 self.assistant_text/reasoning_text（不是 self.stream_acc）：
        # 到这里最后一步的流已正常走完，且静默救回若提升了思考为正文，只有
        # self.assistant_text 反映提升结果（absorb_reply_rescue 直接改它，不回写 stream_acc）。
        assistant_message = self.assistant_text or ""
        reasoning_message_content = self.reasoning_text or ""
        _last_call_meta = self.last_call_meta
        _run_finalize.drop_kernel_appended_tail(self.chat_messages, self.chat_run_id)
        # 收尾 meta 对齐：并入运行期间别的写者（工具/端点手术写）落下的会话级字段，
        # 避免随后的全量根 meta SET 用本轮陈旧快照覆盖它们。只需要 meta ——
        # 曾在这里 `_conversation_store.load()` 全量装载+解密整个对话（O(n) 且同步
        # 钉事件循环），末 token→done 的延迟随对话长度线性涨（2026-07-23 修）。
        try:
            _db = getattr(self.runtime, "database", None)
            _meta_now: Dict[str, Any] = (
                _db.load_meta(self.conversation_id, owner_id=self.user_id) if _db is not None else None
            ) or {}
            apply_compaction_snapshot(self.session.meta, _meta_now)
            for _k, _v in _meta_now.items():
                if _k not in ("messages", "context_summaries", "active_context_summary_id", "context_projection_state_v1"):
                    self.session.meta[_k] = _v
        except Exception as e:
            logger.warning(f"[{self.request_id}] {_time_offset(self.request_start_time)} 收尾 meta 对齐失败，使用内存中的 meta: {e}")
        final_messages = self.chat_messages
        # 若 continue_agent 拼接前的旧尾条以半截未闭合 `<flops_ref...` 收尾，记录接缝起点，
        # 仅在 LANDED_CONCAT 时对 `[seam_idx:]` 做一次局部规范化（绝不重扫前半段已落库的 card 快照）。
        _concat_seam_idx: Optional[int] = None
        if self.continue_agent and final_messages:
            _prev_tail = final_messages[-1]
            if (
                _prev_tail.get("role") == "assistant"
                and not _prev_tail.get("tool_calls")
                and isinstance(_prev_tail.get("content"), str)
            ):
                _concat_seam_idx = find_incomplete_ref_seam_idx(_prev_tail["content"])
        _landed = _run_finalize.land_final_assistant_message(
            final_messages,
            text=assistant_message,
            reasoning=reasoning_message_content,
            call_meta=_last_call_meta,
            continue_agent=self.continue_agent,
            build_message=lambda text: self._assistant_with_reasoning(text, reasoning_message_content),
        )
        logger.info(f"[{self.request_id}] {_time_offset(self.request_start_time)} 最终 assistant 落位: {_landed}")
        if (
            _landed == _run_finalize.LANDED_CONCAT
            and _concat_seam_idx is not None
            and final_messages
            and isinstance(final_messages[-1].get("content"), str)
        ):
            try:
                _full_concat = cast(str, final_messages[-1]["content"])
                _run_obj_fin = getattr(self, "run", None)
                _stitched = await _expand_ref_markers_in_assistant(
                    _full_concat[_concat_seam_idx:],
                    fallback_device_id=self.active_device_id,
                    user_id=self.user_id,
                    allow_card_read=self._can_auto_read_ref_card(),
                    conversation_id=self.conversation_id,
                    run_id=self.chat_run_id,
                    is_cancelled=lambda: bool(getattr(_run_obj_fin, "stop_requested", False)),
                )
                final_messages[-1]["content"] = _full_concat[:_concat_seam_idx] + _stitched
            except Exception as _seam_exc:
                logger.warning(f"[{self.request_id}] 续写接缝规范化代码引用失败: {_seam_exc}", exc_info=False)
        # 代码引用标记（<flops_ref .../> 与兼容旧 [[ref:...]]）已前移至 build_reply()（在
        # responses_metadata.pack_history 计算指纹之前）以及 _append_cancel_snapshot_messages()
        # 完成规范化与 card 回读：此处不再对尾条整段二次扫描，避免破坏原生 Responses 指纹，
        # 也避免 continue_agent 拼接时重扫/降级前半段已落库的 card 快照。
        self.session.meta["messages"] = final_messages
        self.chat_messages[:] = final_messages
        final_conversation = self.session.meta
        try:
            final_conversation["usage_stats"] = merge_usage_stats(
                self.usage_stats_at_request_start, self.usage_session.to_dict(), MODEL_PRICE_REFERENCE,
            )
        except Exception as _ue:
            logger.warning(f"[{self.request_id}] {_time_offset(self.request_start_time)} 合并 usage_stats 失败: {_ue}", exc_info=False)
        _t_finish_save = time.time()
        # 收尾持久化切框架细粒度 persist（胖 save 调用面退役首步，台账 2026-07-24）：
        # - messages：框架 sync_session 三形态（追加/截断/等长换尾）只写差异 ——
        #   「收尾只动末条」不再靠 unchanged_prefix_len 提示参数（§3.3 要它从协议消失）；
        # - meta：patch_meta 手术合并写。两个前置已盘清：① patch 无删除语义 ——
        #   收尾流程不依赖 meta 字段删除传播（运行态标记走框架 None 约定、mirror 字段
        #   root 本就是权威、_history_revision 从不落盘）；② 拆两步的崩溃窗口 ——
        #   与 run 内各保存点同级，可接受。均下线程（redis-py 线程安全，K_conv
        #   contextvar 随 to_thread 复制传播）。
        # 排除存储自维护字段：message_count / leaf_msg_id 由粒度原语随写维护，
        # 用内存陈旧值 patch 会回退它们。
        await self.runtime.persist_session_delta(self.session, keys=self.keys)
        _meta_fields = {
            k: v for k, v in final_conversation.items()
            if k not in ("messages", "context_summaries", "message_count", "leaf_msg_id")
        }
        # 布局字段（cowriter_layout/_seq）整对剔除：两个写者（HTTP 端点 / run 内 agent 工具）
        # 现在都在改动发生的当下直接 patch 根 key，根 key 恒为最新。session.meta 上的那份只是
        # 内存投影（且可能是 run 入场快照），拿它 patch 回去只会把用户 run 期间的改动按 run
        # 起点的值盖掉 ——「布局跑完一轮就回退」的直接根因。收尾一律不写布局。
        for _lk in LAYOUT_META_FIELDS:
            _meta_fields.pop(_lk, None)
        # A continue may rename this conversation while its current turn runs.
        # Do not overwrite that authoritative explicit title with the run snapshot.
        _title_redis = redis_clients.redis_client_user
        _latest_meta = json.loads((_title_redis.get(self.conv_key) if _title_redis is not None else None) or "{}")
        for _tk in ("title", "title_ciphertext", "title_user_set", "title_source"):
            _meta_fields.pop(_tk, None)
        if _latest_meta.get("title_user_set"):
            final_conversation["title_user_set"] = True

        await self.runtime.patch_session_meta(self.session, _meta_fields)
        logger.info(
            f"[{self.request_id}] {_time_offset(self.request_start_time)} "
            f"收尾落库完成（{(time.time() - _t_finish_save) * 1000:.0f}ms，{len(final_messages)} 条）"
        )
        # The sidebar title is public in an otherwise plaintext conversation.
        from .agent_run_crypto import message_scope
        from .message_list import (
            MessageList,
            collect_recent_messages_async,
            collect_recent_suffix_async,
        )
        from .smart_summary import is_substantive_user_message

        protected = active_agent_run_crypto.get()
        if not final_conversation.get("title_user_set"):
            def _is_public_title_msg(message: Dict[str, Any]) -> bool:
                return (
                    message.get("role") in ("user", "assistant")
                    and message_scope(message) is None
                    and (protected is None or not protected.owns(self.user_id, self.conversation_id, message))
                )

            title_messages = await collect_recent_messages_async(
                final_messages, _is_public_title_msg, limit=12,
            )
            _title_user_count: Optional[int] = None
            if (
                isinstance(final_conversation.get("forked_from"), dict)
                and isinstance(final_messages, MessageList)
                and final_messages.is_windowed
            ):
                def _count_public_title_users() -> int:
                    if protected is None and hasattr(self.session, "has_protected_history"):
                        if not cast(Any, self.session).has_protected_history():
                            return int(cast(Any, self.session)._count_user_turns_from(0))
                    total = 0
                    for batch in final_messages.iter_batches(start=0, batch_size=500):
                        for msg in batch:
                            if msg.get("role") == "user" and _is_public_title_msg(msg):
                                total += 1
                    return total

                _title_user_count = await asyncio.to_thread(_count_public_title_users)
            _should_title = (
                should_run_title_agent(final_conversation, title_messages, user_message_count=_title_user_count)
                if _title_user_count is not None
                else should_run_title_agent(final_conversation, title_messages)
            )
        else:
            title_messages = []
            _should_title = False
        if _should_title and not self._direct_subagent_terminal_step:
            _messages_for_title = build_title_agent_input(title_messages)
            _cur_title = (final_conversation.get("title") or "").strip() or "新对话"

            title_origin = request_capture.auxiliary_origin(
                self.user_id, self.conversation_id, self.chat_run_id, self.request_id,
                final_conversation.get("k_conv_blob"), encrypted=bool(final_conversation.get("encrypted")),
            )

            async def _k_title_bg(_msgs: List[Dict[str, Any]], _cur: str) -> None:
                try:
                    _nu, _nt, _tu = await asyncio.to_thread(
                        _suggest_conversation_title_sync, _cur, _msgs,
                        self.request_id, self.request_start_time, self.model_for_user or self.model_for_user, title_origin,
                    )
                    if _nu and _nt:
                        # Explicit rename can arrive while automatic naming awaits its model.
                        _title_r = redis_clients.redis_client_user
                        _now_meta = json.loads((_title_r.get(self.conv_key) if _title_r is not None else None) or "{}")
                        if _now_meta.get("title_user_set"):
                            return
                        final_conversation["title"] = _nt
                        _tp: Dict[str, Any] = {"title": _nt}
                        if _tu:
                            try:
                                self.usage_session.add_step(_get_auxiliary_model_id(self.model_for_user or self.model_for_user, "title"), _tu)
                                final_conversation["usage_stats"] = merge_usage_stats(
                                    self.usage_stats_at_request_start, self.usage_session.to_dict(), MODEL_PRICE_REFERENCE,
                                )
                                _tp["usage_stats"] = final_conversation["usage_stats"]
                            except Exception:
                                pass
                        patch_conversation_root_meta(redis_clients.redis_client_user, self.conv_key, _tp, encrypt_fields=["title"])
                        await _sidebar_refresh_notifier(self.user_id, reason="title")
                except Exception as _te2:
                    logger.warning(f"[{self.request_id}] 标题 agent 后台执行失败: {type(_te2).__name__}", exc_info=False)

            asyncio.create_task(_k_title_bg(_messages_for_title, _cur_title))
        # 智能概括与标题同为收尾后的旁路：从已持久化的根 meta 读取最新印象，
        # 不占用 SSE / 交互收尾；调用失败时保留上一版概括（从未生成时才显示 preview）。
        # smart_summary 只看最近 3 轮实质 user 及其末条 assistant，无需物化整段前缀。
        if not self._direct_subagent_terminal_step:
            _summary_tail = await collect_recent_suffix_async(
                final_messages, is_substantive_user_message, count=3,
            )
            _summary_messages = [dict(m) for m in _summary_tail]

            async def _k_smart_summary_bg(_msgs: List[Dict[str, Any]]) -> None:
                try:
                    async def _notify(_conv_key: str, _card: Dict[str, Any]) -> None:
                        if _conversation_summary_notifier is not None:
                            await _conversation_summary_notifier(self.user_id, self.conversation_id, _card)

                    await refresh_conversation_summary_after_turn(
                        redis_clients.redis_client_user,
                        self.conv_key,
                        _msgs,
                        self.model_for_user or "",
                        self.request_id,
                        _notify,
                        user_id=self.user_id,
                        conversation_id=self.conversation_id,
                        run_id=self.chat_run_id,
                    )
                except Exception as _summary_error:
                    logger.warning(
                        "[%s] 智能概括后台执行失败: %s", self.request_id,
                        type(_summary_error).__name__ if protected is not None else _summary_error,
                        exc_info=False,
                    )

            asyncio.create_task(_k_smart_summary_bg(_summary_messages))
        # usage_runs（inline 16503-16554）
        try:
            _snap = self.usage_session.to_dict()
            _run_entry: Dict[str, Any] = {
                "run_id": self.chat_run_id,
                "completed_at": datetime.now(timezone.utc).isoformat(),
                "regenerate": bool(self.regenerate),
                "continue_agent": bool(self.continue_agent),
                "after_user_index": self.request_body.get("after_user_index") if self.regenerate else None,
                "last_message_index": len(final_messages) - 1 if final_messages else -1,
                "usage": _snap if _snap else {
                    "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
                    "estimated_cost_usd": 0.0, "by_model": {},
                },
            }
            _ur_raw = final_conversation.get("usage_runs")
            _ur: List[Any] = cast(List[Any], _ur_raw) if isinstance(_ur_raw, list) else []
            _ur.append(_run_entry)
            if len(_ur) > 500:
                _ur = _ur[-500:]
            final_conversation["usage_runs"] = _ur
            patch_conversation_root_meta(redis_clients.redis_client_user, self.conv_key, {"usage_runs": _ur})
            try:
                if _snap and (int(_snap.get("prompt_tokens") or 0) or int(_snap.get("completion_tokens") or 0)):
                    accumulate_user_usage_for_request(
                        redis_clients.redis_client_user, self.user_id, MODEL_PRICE_REFERENCE, _snap,
                    )
            except Exception as _ue_agg:
                logger.warning(f"[{self.request_id}] 用户级用量聚合失败: {_ue_agg}", exc_info=False)
        except Exception as _ue3:
            logger.warning(f"[{self.request_id}] 写入 usage_runs 失败: {_ue3}", exc_info=False)
        self.final_conversation = final_conversation
        self.final_messages = final_messages

    def _append_cancel_snapshot_messages(self) -> None:
        """同步阶段：直接消费框架权威状态（``in_dispatch`` / ``dispatch_committed_count`` /
        ``stream_acc``）把打断快照追加到内存 ``chat_messages``（零历史倒扫、无 await 挂起点）。

        框架保证：
        - ``in_dispatch=True`` 严格对应已提交工具步的派发在途期，且 ``dispatch_committed_count``
          在每次 ``session.append(tool_msg)`` 后同步自增（早于 ``on_tool_result`` 全部 await），
          故未落盘槽位精确为 ``tcd[dispatch_committed_count:]``；
        - ``stream_acc`` 非 None 严格对应尚未提交且未作废的活体 LLM 流。
        """
        _acc = self.stream_acc
        assistant_message = (_acc.text or "") if _acc is not None else ""
        if assistant_message and (
            "<flops_ref" in assistant_message
            or "[[ref:" in assistant_message
            or "</flops_ref>" in assistant_message
        ):
            try:
                assistant_message = _normalize_ref_markers_in_assistant_sync(assistant_message)
            except Exception as _ref_exc:
                logger.warning(f"[{self.request_id}] 打断快照规范化代码引用失败: {_ref_exc}", exc_info=False)
        reasoning_message_content = (_acc.reasoning or "") if _acc is not None else ""
        reasoning_started_ts = self.reasoning_started_ts
        reasoning_ended_ts = self.reasoning_ended_ts
        _last_call_meta = self.last_call_meta
        if self.in_dispatch:
            # 工具执行期被打断：从框架已提交计数起补未落盘槽位的 synthetic tool 行 + 尾注
            tcd = self.tool_calls_dict or self._tool_calls_to_dict(self.tool_calls)
            _slot = int(self.dispatch_committed_count or 0)
            _partial: Optional[Dict[str, Any]] = None
            if getattr(self, "_active_tool_index", None) == _slot:
                try:
                    _p = finalize_exec_terminal_result(dict(self.acc_partial or {}))
                    if isinstance(_p, dict):
                        _p = cast(Dict[str, Any], _p)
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
            self.chat_messages.append({"role": "assistant", "content": CHAT_INTERRUPT_MARK})
            self.stream_acc = None
            self.in_dispatch = False
            self._active_tool_index = None
            return
        _atc = _acc.tool_calls() if _acc is not None else []
        _tcd_snap: List[Dict[str, Any]] = []
        for _d in _atc:
            _fn = getattr(_d, "function", None)
            _name: str = ((getattr(_fn, "name", None) or "") if _fn is not None else "").strip()
            _args: str = ((getattr(_fn, "arguments", None) or "") if _fn is not None else "").strip()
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
                "id": str(getattr(_d, "id", None) or "").strip() or f"call_{uuid.uuid4().hex[:12]}",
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
            _am["run_id"] = self.chat_run_id
            if _last_call_meta:
                _am.setdefault("metadata", {})["llm"] = dict(_last_call_meta)
            self._mark_reasoning_kind(_am)
            self.chat_messages.append(_am)
            for _tc2 in _tcd_snap:
                _tm2 = {"role": "tool", "tool_call_id": str(_tc2.get("id") or "").strip(),
                        "content": json.dumps({"cancelled": True, "error": CHAT_INTERRUPT_MARK},
                                              ensure_ascii=False)}
                self.chat_messages.append(_tm2)
            self.chat_messages.append({"role": "assistant", "content": CHAT_INTERRUPT_MARK})
        else:
            _body = ((assistant_message + "\n\n" + CHAT_INTERRUPT_MARK)
                     if assistant_message else CHAT_INTERRUPT_MARK)
            _m_cancel = self._assistant_with_reasoning(_body, reasoning_message_content)
            self.chat_messages.append(_m_cancel)
        self.stream_acc = None
        self._active_tool_index = None

    async def _persist_after_interrupt(self) -> None:
        """Persist the appended interruption snapshot, propagating storage failure."""
        await self._sync_messages_and_touch()

    async def _drain_task_events_at_turn_end(self) -> Optional[List[Any]]:
        """收束点：pending_task_events 非空则 drain 进历史并落库，返回事件列表供发帧与续跑判定；空返回 None。
        只在真正的收束点被调（should_continue 的 had_tools 门禁）：收尾正文轮已落进历史，直接 append 任务事件
        即合法，**不补造 assistant 轮**。

        merge_meta/save 走 to_thread：save 非追加时会走 save_merged_conversation 全量重写分支
        （秒级税），裸同步跑会钉住事件循环——llen 是单次 O(1) Redis 往返，量级上不值得同样包一层。"""
        r = redis_clients.redis_client_user
        if not r:
            return None
        try:
            if int(r.llen(pending_task_events_key(self.user_id, self.conversation_id)) or 0) <= 0:
                return None
        except Exception:
            return None
        if _drain_pending_task_events_into_messages is not _ORIG_DRAIN_TASK_EVENTS:
            drained = _drain_pending_task_events_into_messages(
                self.user_id, self.conversation_id, self.chat_messages
            )
            if not drained:
                return None
            # No successful persistence means no delivery/continuation acknowledgement.
            await self._sync_messages_and_touch()
            logger.info(
                f"[{self.request_id}] {_time_offset(self.request_start_time)} "
                f"回合收尾 drain {len(drained)} 条 task_event（复用 K_conv）"
            )
            return drained

        events = peek_pending_task_events(self.user_id, self.conversation_id)
        if not events:
            return None
        candidate_ids = task_event_message_ids(events)
        from .flops_session import FlopsSession
        from .message_list import MessageList
        target_messages = self.chat_messages
        sess = getattr(self, "session", None)
        if sess is not None and getattr(sess, "messages", target_messages) is not target_messages:
            return None
        if isinstance(sess, FlopsSession) and sess.messages is target_messages:
            existing: Set[str] = await sess.existing_message_ids_async(candidate_ids)
        elif isinstance(target_messages, MessageList):
            existing = await target_messages.existing_ids_async(candidate_ids)
        else:
            existing = {str(m.get("_msg_id") or "") for m in target_messages}
        # Immediately after the read await (with zero suspension points before
        # splicing), abort with zero side effects if chat_messages or session.messages
        # identity diverged. Receipts stay in Redis for retry once realigned.
        if self.chat_messages is not target_messages:
            return None
        if sess is not None and (
            getattr(self, "session", None) is not sess
            or getattr(sess, "messages", None) is not target_messages
        ):
            return None
        drained = apply_drained_task_events_into_messages(
            self.user_id,
            self.conversation_id,
            target_messages,
            events,
            existing_ids=existing,
        )
        if not drained:
            return None
        # No successful persistence means no delivery/continuation acknowledgement.
        await self._sync_messages_and_touch()
        logger.info(
            f"[{self.request_id}] {_time_offset(self.request_start_time)} "
            f"回合收尾 drain {len(drained)} 条 task_event（复用 K_conv）"
        )
        return drained

    async def _prepare_regenerate_anchor(self) -> None:
        if hasattr(self, "_regenerate_anchor"):
            return
        body = cast(Optional[Dict[str, Any]], getattr(self, "request_body", None))
        if getattr(self, "regenerate", False) or (body and body.get("internal_resume_run_id")):
            self._regenerate_anchor = await asyncio.to_thread(self._load_regenerate_anchor)
        else:
            self._regenerate_anchor = None

    def _load_regenerate_anchor(self) -> tuple[int, str] | None:
        from .data import message as message_data, run_boundary
        from .session_ops import regenerate_anchor_index

        row = run_boundary.get(self.chat_run_id, user_id=self.user_id, conversation_id=self.conversation_id)
        if row is None or row["trigger_kind"] != "regenerate":
            if self.regenerate:
                raise PreflightError("无法验证本轮重答锚点。")
            return None
        history = self.session.messages
        start = int(row["start_exclusive_end"])
        if not 0 <= start < len(history) or (
            start > 0 and history[start - 1].get("_msg_id") != row["prefix_last_msg_id"]
        ):
            raise PreflightError("本轮重答锚点已失效。")
        # Older run rows may point at a companion rather than its user turn.
        try:
            index = regenerate_anchor_index(self.session, start)
        except ValueError as exc:
            raise PreflightError("本轮重答锚点已失效。") from exc
        anchor = history[index]
        message_id = str(anchor.get("_msg_id") or "")
        head = message_data.load_head_state(self.conversation_id, owner_id=self.user_id)
        epoch = row["recorded_prefix_epoch"]
        slot = message_data.canonical_message_slot(self.conversation_id, message_id, owner_id=self.user_id)
        if not message_id or slot is None or head is None or (
            epoch is not None and not message_data.is_prefix_intact_since(
                self.conversation_id, from_prefix_epoch=int(epoch), to_prefix_epoch=head.prefix_epoch,
                last_storage_index=slot,
            )
        ):
            raise PreflightError("本轮重答锚点已失效。")
        return index, message_id

    @request_capture.capture_compaction_schedule
    async def _await_compaction_pre_loop(
        self, conversation: Dict[str, Any], main_model_for_compress: str, *, extra_tokens: int = 0,
    ) -> None:
        """在安全预算处等待压缩；也用于工具步之后和最终 wire 重计后的恢复。"""
        if not conversation or getattr(self, "_regenerate_anchor", None) is not None:
            return
        try:
            drained = await await_context_compaction_if_past_hard_limit(
                user_id=self.user_id,
                conversation_id=self.conversation_id,
                redis_client=redis_clients.redis_client_user,
                redis_key=self.conv_key,
                meta=conversation,
                main_model_id=main_model_for_compress,
                primary_system_l1_chars=self.primary_cc,
                tools_schema_l1_chars=self.tools_cc,
                primary_system_l1_tokens=(self.primary_tok or 0) + max(0, extra_tokens),
                tools_schema_l1_tokens=self.tools_tok,
                request_id=self.request_id,
                max_drain_rounds=3,
                budget_tokens=context_wire_safe_tokens(main_model_for_compress),
                before_drain=self._sync_messages_and_touch,
            )
            self._context_hard_drain_failed = not drained
            if not drained:
                logger.error(
                    "[%s] context_compress hard gate could not reach its budget; "
                    "final wire will require emergency trimming",
                    self.request_id,
                )
        except Exception as exc:
            # This method is called only after the pre-check found an oversized
            # projection. Swallowing its failure used to turn a failed hard gate into
            # an oversized provider request; preserve availability via the bounded wire
            # fallback, never by sending the original payload.
            self._context_hard_drain_failed = True
            logger.exception(
                "[%s] context_compress hard gate failed (%s); final wire will require emergency trimming",
                self.request_id,
                type(exc).__name__,
            )

    @request_capture.capture_compaction_schedule
    async def _schedule_compaction_pre_loop(self, conversation: Dict[str, Any], main_model_for_compress: str) -> None:
        """进循环前：空闲时调度一次异步压缩。"""
        if not conversation or getattr(self, "_regenerate_anchor", None) is not None:
            return
        try:
            sched = await schedule_async_compaction_if_idle(
                user_id=self.user_id,
                conversation_id=self.conversation_id,
                redis_client=redis_clients.redis_client_user,
                redis_key=self.conv_key,
                main_model_id=main_model_for_compress,
                primary_system_l1_chars=self.primary_cc,
                tools_schema_l1_chars=self.tools_cc,
                primary_system_l1_tokens=self.primary_tok,
                tools_schema_l1_tokens=self.tools_tok,
                request_id=self.request_id,
                conversation_hint=conversation,
            )
            if sched in ("scheduled", "running"):
                logger.info(f"[{self.request_id}] {_time_offset(self.request_start_time)} context_compress 异步状态: {sched}")
        except Exception:
            pass

    async def _prepare_context_for_request(self) -> None:
        """每次模型请求前使用本步消息、system 和工具集合检查压缩预算。"""
        await self._prepare_regenerate_anchor()
        if not self.main_model_for_compress:
            return
        self.main_model_for_compress = self.model_for_user or self.main_model_for_compress
        self.session.meta["messages"] = self.chat_messages
        request_tools: List[Any] = [] if self.reply_rescue and self.reply_rescue.get("drop_tools") else self._model_tools()
        tools_json = json.dumps(request_tools, ensure_ascii=False, separators=(",", ":"))
        self.tools_cc, self.tools_tok = len(tools_json), estimate_tokens(tools_json)
        _cur_st = self.session.meta.get("context_projection_state_v1")
        _cur_proj = str(cast(Dict[str, Any], _cur_st).get("projection_id") or "") if isinstance(_cur_st, dict) else ""
        _cur_last = str(self.chat_messages[-1].get("_msg_id") or "") if self.chat_messages else ""
        _sig: Tuple[int, str, str, str, int, int] = (
            len(self.chat_messages), _cur_last, _cur_proj,
            self.main_model_for_compress, int(self.primary_tok or 0), int(self.tools_tok or 0),
        )
        if _sig == getattr(self, "_context_prepared_sig", None) and not self.reply_rescue:
            self._context_hard_drain_failed = False
            return
        from . import context_policy
        await asyncio.to_thread(context_policy.ensure, self.user_id, self.conversation_id,
            self.session.meta, self.main_model_for_compress)
        dirty = await asyncio.to_thread(
            repair_stale_context_summary, self.session.meta,
            model_id=self.main_model_for_compress,
        )
        if dirty:
            await asyncio.to_thread(
                update_root_meta_active_summary_id,
                redis_clients.redis_client_user, self.conv_key,
                self.session.meta.get("active_context_summary_id"),
            )
        self._context_hard_drain_failed = False
        await self._await_compaction_pre_loop(self.session.meta, self.main_model_for_compress)
        await self._schedule_compaction_pre_loop(self.session.meta, self.main_model_for_compress)
        _after_st = self.session.meta.get("context_projection_state_v1")
        _after_proj = str(cast(Dict[str, Any], _after_st).get("projection_id") or "") if isinstance(_after_st, dict) else ""
        self._context_prepared_sig = (
            len(self.chat_messages), _cur_last, _after_proj,
            self.main_model_for_compress, int(self.primary_tok or 0), int(self.tools_tok or 0),
        )

    async def _safety_prepare(self, call: Any, result: Any, idx: int) -> Tuple[bool, Any]:
        """敏感命令二次确认 staging（内联 16855-17045 等价）。

        返回 (handled, result)：
          handled=False → 非敏感路径 / tmp 预放行已代执行，直接用 result
          handled=True  → 已把审核结论 staged 进 runner 态，交 after_execute 分派
        """
        tool_name = call.function.name
        parsed: Dict[str, Any] = self.parsed_tool_args or {}
        i = int((self.slot_index or 0))
        tcd = self.tool_calls_dict or []
        command_text, cwd_text = _sens_dec.extract_command_and_cwd(result, parsed)
        self.safety_poll = None
        self.safety_suspend = False
        self.safety_rejected = False
        self.safety_review_events = []
        self.safety_result = result

        def _reexec_with_approval() -> Any:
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
                registry=self.runtime.registry, session=self.session, runtime=self.runtime,
                origin_device_id=self._tool_origin_device_id(),
            ))

        # 策略强制确认（policy_force_confirm）：工具自己声明「这个动作必须让用户点头」，
        # 例如资源节点发微信。tmp/ 预放行是给工作区内命令用的，不能把这类对外动作也一起放行。
        _force_confirm = bool(result.get("policy_force_confirm"))

        # 工作区 tmp/ 预放行：直接带 __double_check_approved 代执行，不走审核
        _wr = _get_workspace_root_for_local_tool_session(self.user_id, self.session.meta, parsed)
        if not _force_confirm and _should_skip_local_exec_sensitive_scan(cwd_text, command_text, _wr or None):
            return False, await _reexec_with_approval()

        _matched_raw = result.get("matched_rules")
        _matched: List[Any] = cast(List[Any], _matched_raw) if isinstance(_matched_raw, list) else []
        _exec_ctx = _sens_dec.build_delete_review_context(tool_name, result)

        self.current_tool_result = result
        await stage_safety_review(
            self, i, tcd, tool_name, parsed, command_text, cwd_text,
            _matched,
            str(result.get("decision") or "need_confirm_after_warning").strip(),
            str(result.get("reason") or "").strip(),
            str(result.get("advice") or "").strip(),
            _exec_ctx, self.chat_messages,
        )
        _review = self.safety_review
        _decision = _sens_dec.normalize_review_decision(_review)

        if self.safety_suspend:
            return True, result  # _stage_safety_review 已 staged 挂起 marker/事件

        if _decision == _sens_dec.DECISION_NEED_CONFIRM:
            _review_id = self.safety_review_id

            async def _safety_poll() -> Any:
                """阻塞等待模式：等用户在确认卡上点选，返回最终 result。"""
                _payload = await wait_sensitive_review_decision(
                    user_id=self.user_id, conversation_id=self.conversation_id,
                    review_id=_review_id,
                    timeout_seconds=SENSITIVE_REVIEW_WAIT_SECONDS,
                )
                _terminal = _sens_dec.resolve_decision_payload(str(_payload.get("status") or ""), _review)
                if _terminal is not None:
                    return _terminal
                # approved：带 __double_check_approved 重跑；执行端仍拦就按拒绝处理防死循环
                _r = await _reexec_with_approval()
                if isinstance(_r, dict) and cast(Dict[str, Any], _r).get("requires_double_check"):
                    return _sens_dec.still_blocked_result(_review)
                return cast(Any, _r)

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

    async def _ask_poll(self) -> Any:
        """bridge-subagent ask 的 block-wait 轮询（内联同源）：pending → None 续等，
        answered/timeout/cancelled → 对应结果形态。"""
        try:
            _redis: Any = redis_clients.redis_client_user
            _raw = _redis.get(_get_ask_user_question_key(self.user_id, self.conversation_id))
        except Exception:
            return None
        _qs = self.aq_questions
        if not _raw:
            return {"success": False, "status": "expired", "questions": _qs,
                    "error": "提问已取消或失效",
                    "agent_hint": "提问未得到回应（取消/失效）。不要替用户猜答案；可重新发起或改用文本询问。"}
        try:
            _p = open_interaction(json.loads(_raw), "questions")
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

    def _bind_request_facts(self) -> None:
        """自绑本轮请求级事实 —— 端点不再向 Runner 递任何装配参数（attach 消亡）。

        身份自框架实体（session / run），请求事实自 ``self.context``（即 ChatRequest，
        经 ``runtime.start(context=req)`` 透传），其余当场衍生。"""
        req = self.context
        self.request_id = req.request_id
        self.request_start_time = req.received_at
        self.user_id = self.session.owner_id
        self.conversation_id = self.session.session_id
        self.chat_run_id = self.run.id if self.run is not None else ""  # pyright: ignore[reportUnnecessaryComparison] —— 框架基类 self.run 构造后恒非 None，保留防御式判断不做控制流精简
        self.conv_key = f"conversation:{self.user_id}:{self.conversation_id}"
        self.chat_messages = self.session.messages
        self.request_body = req.body
        self.client_ip = req.client_ip
        self.flops_auth = req.authorization
        self.active_device_id = req.active_device_id
        self.regenerate = req.regenerate
        self.continue_agent = req.continue_agent
        self.resume_user_interaction = req.resume_user_interaction
        self.background_trigger = req.background_trigger
        self.send_queue_trigger = req.send_queue_trigger
        self.usage_stats_at_request_start = self.session.meta.get("usage_stats")
        self.ask_poll = self._ask_poll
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
        self._bind_thinking_selection()
        self._bind_memory_snapshot()

    def _bind_memory_snapshot(self) -> None:
        """续起（reload 续跑 / 挂起回应）沿用源 run 的记忆定格；新 run 一律从空开始、首建现读。

        源 run 身份：reload 续跑 = internal_resume_run_id（端点已核 owner/conversation）；挂起回应 =
        本会话自己挂起标记里的 run_id。暂存表按 (owner, conversation, run) 取，任一不符即取不到。
        取不到（换进程 / 重启 / 旧 run / 超时）不停 run：只记非敏感原因，首次建 system 时按当前
        身份、绑定与权限现读一次再定格，之后各步照常复用。回应消费、续派与工具幂等走既有路径。"""
        req = self.context
        self._memory_snapshot = None
        self._memory_snapshot_fallback = ""
        self._interaction_resume_noop = False
        self._interaction_resume_marker = None
        self._interaction_resume_cleaned = False
        marker: Dict[str, Any] = self.session.meta.get(self.session.suspended_field) or {}
        marker_run = str(marker.get("run_id") or "")
        if req.internal_resume:
            kind, source_run = "reload_resume", str(req.internal_resume_run_id or "")
        elif req.resume_user_interaction:
            if not isinstance(marker, dict) or not marker:  # pyright: ignore[reportUnnecessaryIsInstance]
                self._interaction_resume_noop = True
                return
            req_body: Dict[str, Any] = getattr(req, "body", None) or {}
            req_answers = req_body.get("answers") if isinstance(req_body, dict) else None  # pyright: ignore[reportUnnecessaryIsInstance]
            if is_interaction_still_pending(
                redis_clients.redis_client_user,
                self.user_id,
                self.conversation_id,
                marker,
                answers=req_answers,
                get_sensitive_review_key=_get_sensitive_review_key,
                get_ask_user_question_key=_get_ask_user_question_key,
            ):
                # 用户尚未提交决策（如重连抢跑）：不消费挂起快照、不占位、静默收束。
                self._interaction_resume_noop = True
                return
            if not claim_interaction_resume(
                redis_clients.redis_client_user,
                self.user_id,
                self.conversation_id,
                marker,
                self.chat_run_id,
            ):
                # 同一挂起交互已被另一条并发续跑认领：不消费快照、不重复执行工具、静默收束。
                logger.info(
                    "[%s] interaction_resume duplicate skipped run=%s source_run=%s kind=%s",
                    self.request_id, self.chat_run_id, marker_run, marker.get("kind"),
                )
                self._interaction_resume_noop = True
                return
            self._interaction_resume_marker = dict(marker)
            kind, source_run = "interaction_resume", marker_run
        else:
            run_memory_snapshot.drop_stale(self.user_id, self.conversation_id, marker_run)
            return
        frozen = run_memory_snapshot.take(self.user_id, self.conversation_id, source_run) if source_run else None
        if frozen is None:
            self._note_memory_snapshot_fallback(f"{kind}_snapshot_missing")
        else:
            self._memory_snapshot = frozen

    async def _cleanup_failed_interaction_resume(self) -> None:
        """续跑 run 在消费挂起交互之前失败：仅清理与本 run 认领完全匹配的挂起态与审核记录，
        绝不误清新审核，并补齐悬空 tool_call 的配对 tool 结果。"""
        if getattr(self, "_interaction_resume_cleaned", False):
            return
        expected_raw: Any = getattr(self, "_interaction_resume_marker", None)
        if not getattr(self, "resume_user_interaction", False) or not isinstance(expected_raw, dict) or not expected_raw:
            return
        expected: Dict[str, Any] = cast(Dict[str, Any], expected_raw)
        self._interaction_resume_cleaned = True
        r = redis_clients.redis_client_user
        if is_interaction_still_pending(
            r,
            self.user_id,
            self.conversation_id,
            expected,
            get_sensitive_review_key=_get_sensitive_review_key,
            get_ask_user_question_key=_get_ask_user_question_key,
        ):
            return

        db: Any = getattr(getattr(self, "runtime", None), "database", None)

        def _matches_expected(stored: Any) -> bool:
            return interaction_markers_match(stored, expected)

        matched = False
        try:
            if db is not None and self.runtime is not None:  # pyright: ignore[reportUnnecessaryComparison] -- runtime may be absent on synthetic test stubs
                matched = await self.runtime.clear_session_suspended_if(
                    self.session,
                    _matches_expected,
                )
            else:
                from_redis = get_pending_user_interaction(self.user_id, self.conversation_id)
                stored = (
                    from_redis
                    if from_redis is not None
                    else (self.session.meta or {}).get(self.session.suspended_field)
                )
                if interaction_markers_match(stored, expected):
                    matched = True
                    self.session.clear_pending_interaction()
        except Exception:
            logger.warning(
                "[%s] failed interaction resume compare-and-clear error conv=%s",
                self.request_id, self.conversation_id, exc_info=True,
            )
            return

        if not matched:
            return

        cleanup_interaction_record(
            r,
            self.user_id,
            self.conversation_id,
            expected,
            get_sensitive_review_key=_get_sensitive_review_key,
            get_ask_user_question_key=_get_ask_user_question_key,
        )

        # 补齐悬空 tool_call 的配对 tool 结果（不执行原工具、只记终止事实）。
        tcid = str(expected.get("tool_call_id") or "").strip()
        if (
            tcid
            and callable(getattr(self.session, "has_tool_call", None))
            and callable(getattr(self.session, "has_tool_result", None))
            and self.session.has_tool_call(tcid)
            and not self.session.has_tool_result(tcid)
        ):
            aborted_payload = {
                "success": False,
                "status": "resume_aborted",
                "executed": False,
                "error": self._error_message or "续跑失败，挂起操作未执行。",
            }
            self.session.append({
                "role": "tool",
                "tool_call_id": tcid,
                "run_id": self.chat_run_id,
                "content": json.dumps(aborted_payload, ensure_ascii=False),
            })
            if db is not None:
                try:
                    await self.persist()
                except PermissionError:
                    # 非加密对话里若 bound_agent 授权已失效，仍允许用公开文案补齐配对 tool 结果，
                    # 绝不触碰受保护消息、也不绕过加密对话的 K_conv。
                    if not bool((self.session.meta or {}).get("encrypted")):
                        c_tok = active_agent_run_crypto.set(None)
                        a_tok = protected_reply.active_run_authorization.set(None)
                        try:
                            await self.persist()
                        except Exception:
                            logger.warning(
                                "[%s] failed interaction resume tool-pair persist fallback failed conv=%s",
                                self.request_id, self.conversation_id, exc_info=True,
                            )
                        finally:
                            protected_reply.active_run_authorization.reset(a_tok)
                            active_agent_run_crypto.reset(c_tok)
                except Exception:
                    logger.warning(
                        "[%s] failed interaction resume tool-pair persist failed conv=%s",
                        self.request_id, self.conversation_id, exc_info=True,
                    )
        try:
            await self.notify_history_changed()
        except Exception:
            pass

    def _note_memory_snapshot_fallback(self, reason: str) -> None:
        """定格条件不具备、改为按当前权限现读：只记非敏感原因（不含记忆正文 / 密钥）。"""
        self._memory_snapshot_fallback = reason
        logger.info("[%s] RUN_MEMORY_SNAPSHOT_FALLBACK run=%s reason=%s",
                    self.request_id, self.chat_run_id, reason)

    def _run_model(self) -> str:
        selection = getattr(self, "_thinking_selection", None)
        return selection.model if selection is not None else get_conversation_model(self.user_id, self.session.meta)

    def _select_thinking(self, selection: run_thinking.ThinkingSelection) -> None:
        self._thinking_selection = selection
        self.thinking_strength_request = selection.requested
        self.model_for_user = selection.model
        if not selection.model and self._is_direct_subagent_run_pending():
            return
        saver = getattr(self.runtime.run_store, "save_thinking_selection", None)
        if saver is not None:
            saver(self.chat_run_id, self.user_id, self.conversation_id, selection.dump())

    def _bound_thinking_selection(self) -> Dict[str, Any]:
        selection = getattr(self, "_thinking_selection", None)
        return selection.bound(self.user_id, self.conversation_id, self.chat_run_id) if selection is not None else {}

    def _bind_thinking_selection(self) -> None:
        req = self.context
        marker: Dict[str, Any] = self.session.meta.get(self.session.suspended_field) or {}
        source_run = (req.internal_resume_run_id if req.internal_resume else
                      str(marker.get("run_id") or "") if req.resume_user_interaction else "")
        selection = None
        source = "new_request"
        if source_run:
            selection, source = run_thinking.restore(
                store=self.runtime.run_store, user_id=self.user_id, conversation_id=self.conversation_id,
                run_id=source_run, messages=self.session.messages, marker=marker,
            )
        elif self.send_queue_trigger:
            item = durable_inbound.next_input(self.user_id, self.conversation_id)
            if item is not None:
                fields: Dict[str, Any] = item["payload"].get("metadata") or {}
                selection = run_thinking.ThinkingSelection.load(fields.get(run_thinking.FIELD))
                if selection is not None and selection.input_id != item["client_msg_id"]:
                    selection = None
                source = "accepted_input"
        if selection is None:
            resuming = req.internal_resume or req.resume_user_interaction
            ignore_request_choices = resuming or req.background_trigger
            if resuming:
                source = "unverifiable_original_choice"
                logger.warning("RUN_THINKING_FALLBACK run=%s source_run=%s reason=%s; using existing model default",
                               self.chat_run_id, source_run, source)
            selection = run_thinking.capture(
                get_conversation_model(self.user_id, self.session.meta),
                {} if ignore_request_choices else req.body,
                user_id=self.user_id,
            )
        self._select_thinking(selection)
        logger.info("RUN_THINKING_BOUND run=%s source_run=%s source=%s model=%s requested=%s",
                    self.chat_run_id, source_run, source, selection.model, selection.requested)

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

    @override
    async def on_run_end(self, status: RunStatus) -> None:
        """框架 drive() 在 run.finish() 之后调：finish 之后的释放 = _teardown_run（密钥登记 /
        keystash 暂存）。硬取消也会到这里（框架在上抛 CancelledError 前调）；finish 自身再被取消
        （SIGTERM）则不调 —— 密钥登记留给 recovery。"""
        await self._teardown_run()
        request = self._recommendation_request
        self._recommendation_request = None
        if self._direct_subagent_terminal_step:
            return
        encrypted = bool(self.session.meta.get("encrypted"))
        keys = self.keys or {}
        if (
            status is not RunStatus.DONE or self.suspend_marker is not None or self.run.stop_requested
        ):
            return
        if (
            not self.final_messages or self.stopped_reason
            or self.finish_reason == "content_filter"
            or (not encrypted and keys.get("k_agent") is not None and self._recommendation_agent is None)
        ):
            logger.info("reply_recommendation run=%s outcome=source_unavailable", self.chat_run_id)
            return
        final = self.final_messages[-1]
        mid = final.get("_msg_id")
        rid = self.chat_run_id
        if not isinstance(mid, str) or not rid or final.get("role") != "assistant" or final.get("run_id") != rid:
            logger.info("reply_recommendation run=%s outcome=source_unavailable", rid)
            return
        content = final.get("content")
        if not isinstance(content, str) or self.runtime.llm is None:
            request = None
        answer: dict[str, Any] = {"role": "assistant", "content": content if isinstance(content, str) else ""}
        if request and request.get("flops_backend") in ("codex", "openai", "xingchiapi"):
            try:
                native = await asyncio.to_thread(
                    responses_metadata.unpack_history, final, user_id=self.user_id,
                    model=self.model_for_user, k_conv=keys.get("k_conv"),
                )
                if native is not None and all(item.get("type") in {"reasoning", "message"} for item in native.items):
                    answer["_responses_history"] = native
            except ValueError:
                # A changed or unreadable item falls back to canonical text.
                pass
        # The projected history already contains the user's real last message.
        user_content = next((m.get("content") for m in reversed(request["messages"])
                             if m.get("role") == "user" and m.get("content")), "") if request else ""
        locale = reply_recommendations.catalog_language(user_content, self.assistant_text)
        reply_recommendations.schedule(
            self.runtime.llm, redis_clients.redis_client_user, self.user_id, self.conversation_id,
            rid, mid, encrypted, keys.get("k_conv"),
            request, answer, self.model_for_user or "", locale,
            agent_binding=self._recommendation_agent, agent_key=keys.get("k_agent"),
            background_tasks=self._recommendation_background_tasks.copy(),
            retry_policy=self.runtime.llm_stream_retry,
            agent_crypto=active_agent_run_crypto.get(),
        )

    async def _teardown_run(self) -> None:
        """历史 _v2_worker finally 的后半段（run.finish() 之后）：清 active run 指针
        + 内存密钥登记 + keystash 暂存。SIGTERM cancel 路径下 finish 内的 await 再抛
        CancelledError → 本方法不执行 —— 密钥登记留给 recovery，设计如此，勿对
        BaseException 强行兜底。"""
        rid = self.chat_run_id
        # active 指针撤下已归框架（Runner.drive 终态守卫清除 + on_session_run_cleared
        # 产品钩子做 unread/inbox 广播）；teardown 不再自清。
        inflight_run_keys.pop(rid, None)
        clear_kconv = getattr(self.run, "clear_kconv_protection", None)
        if callable(clear_kconv):
            clear_kconv()
        keys = self.keys or {}
        if keys.get("k_conv") is not None or keys.get("k_agent") is not None:
            try:
                if keys.get("k_conv") is not None:
                    _keystash.evict(f"kconv:{rid}")
                if keys.get("k_agent") is not None:
                    _keystash.evict(f"kagent:{rid}")
            except Exception:
                pass


    # ── 框架钩子的产品覆写（框架 run_step / loop 直接驱动，无 _h_* 间接层）──────

    @override
    async def plan_step(self) -> StepPlan:
        """step top：产品步态刷新 → 挂起重入 → 桥接/Phase-5.C resume。"""
        if self.step == 0 and getattr(self, "_interaction_resume_noop", False):
            return StepPlan.finish("resume_user_interaction")
        await self._check_bound_agent_authorization()
        await self._prepare_step()
        # 挂起/恢复重入（内联 15411 同源）：必须在 Phase-5.C 检测之前——
        # 挂起轮尾部那条 assistant.tool_calls + 残留 pending_tool_calls 会被
        # Phase-5.C 误判成"派发未收齐"，从而重发 ask_user_question 再问一遍。
        if self.step == 0 and self.send_queue_trigger and not self._send_queue_trigger_consumed:
            # 队列已被别的路径抢先消费（如同刻起的正常 run 在收束点弹走）：本 run 无事可做，
            # 直接收束 —— 绝不能空着往下走，否则模型对着旧历史重答一遍。
            return StepPlan.finish("send_queue_empty")
        if self.step == 0 and self.query is not None and self.query.by is Contributor.ANSWER:
            # 续起：框架把回应（经 resolve_interaction）注入成挂起工具的结果、清标记、落库、发
            # InteractionResolved；没有可应用的待答交互（决策未定 / 标记已清 / 已应答）则收束本 run，
            # 不调模型 —— 否则挂起轮尾部悬空的 tool_call 会被 wire 兜底补成占位、模型误判「已取消」。
            if not await self.apply_answer():
                return StepPlan.finish("resume_user_interaction")
        return await self._plan_step_bridges()

    # ── 人在回路（框架交互协议的产品层）────────────────────────────────────

    @override
    def interaction_marker(self, call: Any, index: int, req: InteractionRequest) -> Dict[str, Any]:
        """挂起标记多记两样：``questions`` 顶层复制（客户端 GET 待答问题的回落读它）、
        ``msg_count_at_suspend``（挂起后有新消息即视同放弃的自愈基线）。"""
        marker = super().interaction_marker(call, index, req)
        marker[run_thinking.FIELD] = self._bound_thinking_selection()
        if req.kind == "ask_user_question":
            marker["questions"] = list(req.payload.get("questions") or [])
        marker["msg_count_at_suspend"] = len(self.chat_messages)
        return marker

    @override
    async def on_interaction_requested(self, req: InteractionRequest, call: Any, index: int) -> None:
        """挂起前的产品旁路：选择题登记 aq Redis 记录（长 TTL，允许事后很久才回应）+ APNs 提醒；
        本 run 的记忆定格暂存进程内，供同进程续起沿用。"""
        run_memory_snapshot.park(self.user_id, self.conversation_id, self.chat_run_id, self._memory_snapshot)
        if req.kind == "ask_user_question":
            record_ask_user_question(
                self, list(req.payload.get("questions") or []), index, SUSPENDED_USER_INPUT_TTL_SECONDS,
            )
            notify_awaiting_user(
                self.user_id,
                self.conversation_id,
                True,
                kind="ask_user_question",
                reason="suspended",
            )

    @override
    async def resolve_interaction(self, pending: Dict[str, Any], query: Query) -> Any:
        """回应 → 挂起那次调用的工具结果，按 kind 分派（选择题 / 敏感确认 / 批量标题授权 /
        对话访问授权），决策未定返回 None。逻辑在 interrupt_helpers.resolve_pending_interaction。"""
        await self._check_bound_agent_authorization()
        pending = open_interaction(pending, "suspend")
        answers = query.content if isinstance(query.content, list) else None
        return await resolve_pending_interaction(
            pending, answers,
            user_id=self.user_id,
            conversation_id=self.conversation_id,
            redis_client=redis_clients.redis_client_user,
            execute_tool_fn=execute_tool,
            tool_domains=list(self.tool_domains_current or ["/tools"]),
            client_ip=self.client_ip,
            request_id=self.request_id,
            get_sensitive_review_key=_get_sensitive_review_key,
            get_ask_user_question_key=_get_ask_user_question_key,
        )

    @override
    def reply_rescue_plan(self):
        """静默救回通道按模型选（框架钩子覆写）：DeepSeek 直连走 chat prefix
        completion（实测通过），其余供应商尾部 system 提示兜底。

        DeepSeek 的 prefix 与 function call 全方位互斥（wire 历史含 tool_calls/
        tool 轮即 400），所以先自查本对话历史——有工具痕迹直接回落 system。
        查历史而非投影：压缩可能把早期工具轮折进摘要，那样查投影会漏判。"""
        _has_fc = self.session.has_any_tool_activity()
        return silent_reply_rescue_plan_for_model(
            self.model_for_user, has_function_calls=_has_fc
        )

    @staticmethod
    def _recent_assistant_has_reasoning(messages: Sequence[Dict[str, Any]]) -> bool:
        """近 12 条里有带 reasoning 的 assistant 轮（合成轮据此补一段思考，与历史一致）。"""
        from .message_list import MessageList, _is_on_running_event_loop  # pyright: ignore[reportPrivateUsage]
        lo = max(0, len(messages) - 12)
        if isinstance(messages, MessageList) and _is_on_running_event_loop():
            lo = max(lo, messages.window_start)
        return any(
            isinstance(messages[i], dict)  # pyright: ignore[reportUnnecessaryIsInstance] —— 消息列表源自 Redis/JSON 落库回读，元素形状不受静态类型保证
            and messages[i].get("role") == "assistant"
            and (messages[i].get("reasoning_content") or "").strip()
            for i in range(lo, len(messages))
        )

    async def _plan_step_bridges(self) -> StepPlan:
        """步顶桥接注入 → SKIP_LLM，否则 PROCEED（原基类 before_step 体）。

        1. 重启续派 —— 框架 resume_dispatch_plan 判定（尾条 assistant.tool_calls 悬空 +
           RunStore 派发登记）→ 直接派发既有调用，跳过 LLM。
        2. ask_user_question 桥接 —— staged 的子 agent 提问 → 注入合成 ask_user_question。
        3. subagent_continue 桥接 —— staged 的用户答案 → 注入合成 subagent_continue。
        """
        request_id = self.request_id
        request_start_time = (self.request_start_time or 0.0)
        messages = self.chat_messages
        self.resume_dispatch_only_this_step = False
        self._ref_auto_open_step_active = False
        self._ref_auto_open_started_at = None
        self._direct_subagent_step_active = False
        self._direct_subagent_started_at = None
        self._slash_skill_step_active = False
        self._slash_skill_started_at = None

        # 1) 重启续派（框架判定：尾条 assistant.tool_calls + RunStore 派发登记）。
        #    产品这边只需把尾条认领为本步的 assistant 轮、标记本步不调 LLM。
        resumed = self.resume_dispatch_plan(messages)
        if resumed is not None:
            _last_msg = messages[-1]
            self.assistant_msg = dict(_last_msg)
            self.tool_message_content = _last_msg.get('content') or ''
            self.resume_dispatch_only_this_step = True
            if any(
                str(
                    getattr(_tc, "id", None)
                    or (cast(Dict[str, Any], _tc).get("id") if isinstance(_tc, dict) else "")
                    or ""
                ).endswith(DIRECT_SUBAGENT_CALL_ID_SUFFIX)
                for _tc in resumed.tool_calls
            ):
                self._direct_subagent_terminal_step = True
            logger.info(
                f"[{request_id}] {_time_offset(request_start_time)} "
                f"reload resume: skip LLM, dispatch existing {len(resumed.tool_calls)} tool_call(s); "
                f"resumed task_ids={sum(1 for r in self.resuming.values() if r.get('task_id'))}"
            )
            return resumed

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
            self.assistant_msg = _bridge_asst
            self.tool_message_content = ""
            self.resume_dispatch_only_this_step = True
            logger.info(
                f"[{request_id}] {_time_offset(request_start_time)} "
                f"自动桥接 pending_question → 注入 ask_user_question（无叙述），跳过 LLM 直接 dispatch"
            )
            return StepPlan.dispatch([_bridge_tc])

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
            self.assistant_msg = _cont_asst
            self.tool_message_content = ""
            self.resume_dispatch_only_this_step = True
            logger.info(
                f"[{request_id}] {_time_offset(request_start_time)} "
                f"自动续接 subagent（无叙述）→ 注入 subagent_continue 把用户选择喂回 session "
                f"{str(_cont_args['session_id'])[:8]}，跳过 LLM 直接 dispatch"
            )
            return StepPlan.dispatch([_cont_tc])

        # 3.5) direct slash subagent (/codex, /cc, /cursor, /agy) zero-LLM terminal dispatch
        direct_subagent_plan = self._plan_direct_subagent_step()
        if direct_subagent_plan is not None:
            return direct_subagent_plan

        # 3.8) structured slash_skill deterministic pre-LLM invocation (local device / cloud skill)
        slash_skill_plan = self._plan_slash_skill_step()
        if slash_skill_plan is not None:
            return slash_skill_plan

        # 4) structured flops_refs pre-LLM auto-open bridge
        auto_open_plan = self._plan_ref_auto_open_step()
        if auto_open_plan is not None:
            return auto_open_plan

        return StepPlan.call_llm()

    def _is_direct_subagent_run_pending(self) -> bool:
        """Return True when this run will terminate on a programmatic direct-subagent step (0 LLM calls).

        Safe to call both BEFORE send_queue_trigger consumes the queue head (peeking durable inbound
        metadata — works on encrypted conversations too via unencrypted `direct_subagent_kind`) and
        AFTER the user turn is appended to `self.chat_messages`.
        """
        if self._direct_subagent_terminal_step:
            return True
        if self.resume_user_interaction or self.background_trigger:
            return False
        from agent.tools.direct_subagent import extract_trailing_unanswered_direct_subagent
        from .message_list import MessageList, _is_on_running_event_loop  # pyright: ignore[reportPrivateUsage]
        _messages = self.chat_messages
        _window_lo = (
            _messages.window_start
            if isinstance(_messages, MessageList) and _is_on_running_event_loop()
            else 0
        )
        _ds_spec, _, _ = extract_trailing_unanswered_direct_subagent(_messages, min_index=_window_lo)
        if _ds_spec is not None:
            return True
        if self.send_queue_trigger and not getattr(self, "_send_queue_trigger_consumed", False):
            try:
                from .data import inbound as _inbound
                nxt = _inbound.next_input(self.user_id, self.conversation_id)
                if nxt is not None and _inbound.is_direct_subagent_payload(nxt.get("payload")):
                    return True
            except Exception:
                pass
        return False

    def _plan_direct_subagent_step(self) -> Optional[StepPlan]:
        """Dispatch a user's direct /codex /cc /cursor /agy command to subagent_start or
        subagent_continue with zero main-LLM calls (neither before nor after dispatch)."""
        if self.resume_user_interaction:
            return None
        from .message_list import MessageList, _is_on_running_event_loop  # pyright: ignore[reportPrivateUsage]

        messages = self.chat_messages
        window_lo = (
            messages.window_start
            if isinstance(messages, MessageList) and _is_on_running_event_loop()
            else 0
        )
        spec, anchor, client_msg_id = extract_trailing_unanswered_direct_subagent(
            messages, min_index=window_lo,
        )
        if spec is None or anchor is None or anchor in self._direct_subagent_attempted_anchors:
            return None

        self._direct_subagent_attempted_anchors.add(anchor)
        fn_name, fn_args = build_direct_subagent_tool_call(spec, client_msg_id=client_msg_id)
        agent_type = str(spec.get("agent_type") or "")
        mode = str(spec.get("mode") or "start")
        is_background = spec.get("background") is True or str(spec.get("execution_mode") or "").strip().lower() == "background"
        run_id = self.chat_run_id or self.request_id
        call_identity = new_call_identity(
            run_id, self.step + 1, getattr(self, "llm_call_identity", None),
        )
        call_meta = build_direct_subagent_programmatic_meta(
            identity=call_identity,
            agent_type=agent_type,
            mode=mode,
            background=is_background,
        )
        tc_id = f"call_{uuid.uuid4().hex[:12]}{DIRECT_SUBAGENT_CALL_ID_SUFFIX}"
        tc: Dict[str, Any] = {
            "id": tc_id,
            "type": "function",
            "function": {
                "name": fn_name,
                "arguments": json.dumps(fn_args, ensure_ascii=False),
            },
        }
        asst_msg: Dict[str, Any] = {
            "role": "assistant",
            "content": None,
            "tool_calls": [tc],
            "run_id": self.chat_run_id or "",
            "metadata": {"llm": call_meta},
        }
        messages.append(asst_msg)
        self.assistant_msg = asst_msg
        self.tool_message_content = ""
        self.resume_dispatch_only_this_step = True
        self.llm_call_identity = call_identity
        self.last_call_meta = call_meta
        self._direct_subagent_started_at = time.time()
        self._direct_subagent_step_active = True
        self._direct_subagent_terminal_step = True
        logger.info(
            f"[{self.request_id}] {_time_offset(self.request_start_time or 0.0)} "
            f"直调 Coding Agent（0 模型推理终结步）→ {fn_name}(agent_type={agent_type}, mode={mode})"
        )
        return StepPlan.dispatch([tc])

    def _plan_slash_skill_step(self) -> Optional[StepPlan]:
        """Deterministically invoke a user-selected slash skill (local device skill with exact
        ``device_id`` via ``invoke_skill_on_executor``, or cloud native/global skill via
        ``invoke_skill``) before the first LLM request, then continue into the LLM step.

        Also folds any pending ref auto-open packages into the same prefix ``open_tool_packages``
        call so messages carrying both a slash skill and ``@refs`` open everything cleanly.
        """
        if self.resume_user_interaction:
            return None
        from .message_list import MessageList, _is_on_running_event_loop  # pyright: ignore[reportPrivateUsage]

        messages = self.chat_messages
        window_lo = (
            messages.window_start
            if isinstance(messages, MessageList) and _is_on_running_event_loop()
            else 0
        )
        spec, anchor, args_text = extract_trailing_unanswered_slash_skill(
            messages, min_index=window_lo,
        )
        if spec is None or anchor is None or anchor in self._slash_skill_attempted_anchors:
            return None

        refs, ref_anchors = extract_trailing_unanswered_user_flops_refs(messages, min_index=window_lo)
        ref_packages: List[str] = []
        if refs and ref_anchors not in self._ref_auto_open_attempted_anchors:
            ref_packages = resolve_ref_auto_open_packages(
                refs,
                opened_packages=self.session.opened_packages,
                overlay_packages=self.session.overlay_packages,
            )

        tool_calls = build_slash_skill_programmatic_tool_calls(
            spec,
            args_text=args_text,
            opened_packages=self.session.opened_packages,
            overlay_packages=self.session.overlay_packages,
            extra_open_packages=ref_packages,
        )
        if not tool_calls:
            return None

        self._slash_skill_attempted_anchors.add(anchor)
        if ref_packages:
            self._ref_auto_open_attempted_anchors.add(ref_anchors)

        opened_in_step: List[str] = []
        for tc in tool_calls:
            fn_raw: Any = tc.get("function")
            if not isinstance(fn_raw, dict):
                continue
            fn: Dict[str, Any] = cast(Dict[str, Any], fn_raw)
            if fn.get("name") == "open_tool_packages":
                try:
                    raw_args = fn.get("arguments")
                    parsed: Any = json.loads(raw_args if isinstance(raw_args, str) and raw_args else "{}")
                    if isinstance(parsed, dict):
                        pkg_paths: Any = cast(Dict[str, Any], parsed).get("package_paths")
                        if isinstance(pkg_paths, list):
                            for p in cast(List[Any], pkg_paths):
                                if isinstance(p, str) and p.strip():
                                    opened_in_step.append(p.strip())
                except Exception:
                    pass

        run_id = self.chat_run_id or self.request_id
        call_identity = new_call_identity(
            run_id, self.step + 1, getattr(self, "llm_call_identity", None),
        )
        call_meta = build_slash_skill_programmatic_meta(
            identity=call_identity,
            source=str(spec.get("source") or "local"),
            packages=opened_in_step or None,
        )
        asst_msg: Dict[str, Any] = {
            "role": "assistant",
            "content": None,
            "tool_calls": tool_calls,
            "run_id": self.chat_run_id or "",
            "metadata": {"llm": call_meta},
        }
        messages.append(asst_msg)
        self.assistant_msg = asst_msg
        self.tool_message_content = ""
        self.resume_dispatch_only_this_step = True
        self.llm_call_identity = call_identity
        self.last_call_meta = call_meta
        self._slash_skill_started_at = time.time()
        self._slash_skill_step_active = True
        logger.info(
            f"[{self.request_id}] {_time_offset(self.request_start_time or 0.0)} "
            f"斜杠技能程序化激活（跳过首轮 LLM 猜测）→ source={spec.get('source')} "
            f"slug={spec.get('slug')} device_id={spec.get('device_id') or '-'}"
        )
        return StepPlan.dispatch(tool_calls)

    def _plan_ref_auto_open_step(self) -> Optional[StepPlan]:
        """Before the first LLM request for a user message carrying structured refs,
        programmatically dispatch ``open_tool_packages`` for required unopened packages.

        Idempotent on retry/resume: once the programmatic assistant+tool turn lands
        (whether it succeeded or failed), ``extract_trailing_unanswered_user_flops_refs``
        stops at that assistant message and never loops.
        """
        if self.resume_user_interaction:
            return None
        from .message_list import MessageList, _is_on_running_event_loop  # pyright: ignore[reportPrivateUsage]

        messages = self.chat_messages
        window_lo = (
            messages.window_start
            if isinstance(messages, MessageList) and _is_on_running_event_loop()
            else 0
        )
        refs, anchors = extract_trailing_unanswered_user_flops_refs(messages, min_index=window_lo)
        if not refs or anchors in self._ref_auto_open_attempted_anchors:
            return None
        packages = resolve_ref_auto_open_packages(
            refs,
            opened_packages=self.session.opened_packages,
            overlay_packages=self.session.overlay_packages,
        )
        if not packages:
            return None

        self._ref_auto_open_attempted_anchors.add(anchors)
        run_id = self.chat_run_id or self.request_id
        call_identity = new_call_identity(
            run_id, self.step + 1, getattr(self, "llm_call_identity", None),
        )
        call_meta = build_programmatic_call_meta(
            source=REF_AUTO_OPEN_SOURCE,
            identity=call_identity,
            packages=packages,
        )
        tc_id = f"call_{uuid.uuid4().hex[:12]}{REF_AUTO_OPEN_CALL_ID_SUFFIX}"
        tc: Dict[str, Any] = {
            "id": tc_id,
            "type": "function",
            "function": {
                "name": "open_tool_packages",
                "arguments": json.dumps({"package_paths": packages}, ensure_ascii=False),
            },
        }
        asst_msg: Dict[str, Any] = {
            "role": "assistant",
            "content": None,
            "tool_calls": [tc],
            "run_id": self.chat_run_id or "",
            "metadata": {"llm": call_meta},
        }
        messages.append(asst_msg)
        self.assistant_msg = asst_msg
        self.tool_message_content = ""
        self.resume_dispatch_only_this_step = True
        self.llm_call_identity = call_identity
        self.last_call_meta = call_meta
        self._ref_auto_open_started_at = time.time()
        self._ref_auto_open_step_active = True
        logger.info(
            f"[{self.request_id}] {_time_offset(self.request_start_time or 0.0)} "
            f"引用自动激活工具包（程序化步，跳过首轮 LLM）→ open_tool_packages({packages})"
        )
        return StepPlan.dispatch([tc])

    @override
    async def project_messages(self) -> List[Dict[str, Any]]:
        """历史 → 本次 wire（框架 project_messages 覆写）：上下文摘要投影 + 读时分级裁剪。

        每步现算，不再维护平行列表。重活（按需解密 + tool 分级 + expand/裁剪）
        丢线程池，别钉住事件循环。尾部 zwsp 占位是续写口径的 wire-only 补丁，不进历史。
        """
        history = self.chat_messages
        # Pre-warm tool-activity flag off-loop so synchronous reply_rescue_plan on the
        # event loop never touches SQLite on windowed sessions.
        if getattr(self.session, "_cached_has_tool_activity", True) is None:
            await asyncio.to_thread(self.session.has_any_tool_activity)
        anchor = getattr(self, "_regenerate_anchor", None)
        self._regenerate_wire_user_index = None
        if anchor is not None:
            from . import context_policy
            try:
                projection, self._regenerate_wire_user_index = await asyncio.to_thread(
                    context_policy.project_regenerate, {**self.session.meta, "messages": history},
                    user_id=self.user_id, conversation_id=self.conversation_id, anchor=anchor,
                    fixed_overhead_tokens=(self.primary_tok or 0) + (self.tools_tok or 0),
                    format_metadata=format_message_metadata,
                )
            except context_policy.stable.ProjectionFailure as exc:
                raise PreflightError("无法在保留重答锚点的情况下构建上下文。") from exc
        else:
            projection = await asyncio.to_thread(
                prepare_context_projection,
                {**self.session.meta, "messages": history},
                format_metadata=format_message_metadata,
                primary_system_l1_chars=self.primary_cc,
                tools_schema_l1_chars=self.tools_cc,
                primary_system_l1_tokens=getattr(self, "primary_tok", None),
                tools_schema_l1_tokens=getattr(self, "tools_tok", None),
                model_id=self.main_model_for_compress,
                backfill=getattr(self, "_context_backfill", True),
            )
        self._context_projection_tokens = projection.total_tokens
        self._context_policy_trace = getattr(projection, "policy_trace", None)
        projected = with_user_attachment_context(projection.messages, wire_only=True)
        if self.session.meta.get("encrypted"):
            _kconv_for_refs = (self.keys or {}).get("k_conv")
            if _kconv_for_refs is None:
                from agent.crypto_system.crypto_context import get_active_kconv
                _kconv_for_refs = get_active_kconv()
            if _kconv_for_refs is not None and redis_clients.redis_client_user is not None:
                projected = await asyncio.to_thread(
                    enrich_projected_conversation_ref_meta,
                    projected,
                    history[projection.tail_start:],
                    redis=redis_clients.redis_client_user,
                    user_id=self.user_id,
                    conversation_id=self.conversation_id,
                    key=_kconv_for_refs,
                )
        if self.inject_zwsp_user_for_llm:
            projected = list(projected) + [{"role": "user", "content": "\u200b"}]
        if anchor is not None:
            self._regenerate_wire_user_count = sum(m.get("role") == "user" for m in projected)
        projected = responses_metadata.add_projection_markers(projected, history[projection.tail_start:], self.model_for_user)
        if any(channel in (self.model_for_user or "") for channel in (":codex/", ":openai/", ":gemini/", ":anthropic/", ":xingchiapi/")):
            from agent.llm_system.model_identity import owner_of
            if owner_of(self.model_for_user) != self.user_id:
                raise ValueError("Responses native history model owner mismatch")
            self._responses_history = {}
            # Projection deliberately strips product metadata. Its returned tail_start
            # and assistant order identify the selected canonical tail without scanning
            # omitted history or matching duplicate text across different attempts.
            originals = [m for m in history[projection.tail_start:] if m.get("role") == "assistant"]
            assistants = [m for m in projected if m.get("role") == "assistant"]
            if len(originals) != len(assistants):
                raise ValueError("native response projection identity mismatch")
            for m, original in zip(assistants, originals):
                metadata = cast(Dict[str, Any], original.get("metadata") or {})
                native = responses_metadata.unpack_history({**m, "metadata": metadata}, user_id=self.user_id,
                    model=self.model_for_user, k_conv=(self.keys or {}).get("k_conv"))
                if native is None:
                    continue
                key = str(m.get("_responses_history_key") or "")
                if not key:
                    continue
                self._responses_history[key] = native
        return projected

    async def _publish_context_usage(
        self, *, wire: Optional[List[Dict[str, Any]]] = None,
        tools: Optional[List[Any]] = None, partial: bool = False, persist: bool = False,
        stream_complete: bool = False, extra_meta: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Numeric display at request/saved-step boundaries; never per output block.

        Streaming publication remains disabled, including callers from older event
        hooks. End-of-stream correction uses counters only. Saved-step reconstruction
        is cached by its boundary and never runs once per result in a tool batch.
        Returns True when ``persist=True`` actually committed ``patch_meta`` (or reused
        an already-persisted identical snapshot).
        """
        if partial and not stream_complete:
            return False
        if wire is None and not partial and not persist:
            return False
        if not self.model_for_user or not getattr(self, "_step_system_content", None):
            return False
        did_persist = False
        try:
            if not self._context_usage_initialized:
                self._context_usage_anchor = context_usage.saved_anchor(
                    self.session.meta, self.user_id, self.conversation_id,
                )
                self._context_usage_initialized = True
            observation: Dict[str, Any] = self._context_usage_request or self.session.meta.get(context_usage.SNAPSHOT_KEY) or self._context_usage_anchor or {}
            cache_key: Any = None
            cache_hit = False
            if partial:
                if self._context_usage_wire_snapshot is None or self._context_usage_request is None:
                    return False
                snapshot = context_usage.stream_snapshot(self._context_usage_wire_snapshot,
                    self._context_usage_request, self._context_usage_stream, self._last_stream_usage_raw)
            else:
                active_tools = tools if tools is not None else self._model_tools()
                boundary = context_usage.history_boundary(self.session.meta, self.chat_messages)
                tail = self.chat_messages[-1] if self.chat_messages else {}
                cache_key = (boundary, self.model_for_user, self.request_id,
                    id(self._step_system_content), id(self.available_tools), len(active_tools),
                    id(tail), id(tail.get("content")), id(tail.get("tool_calls")),
                    getattr(self, "_context_backfill", True), self.inject_zwsp_user_for_llm,
                    self.session.meta.get("context_projection_state_v1", {}).get("projection_id"))
                if wire is None and cache_key == self._context_usage_cache_key and self._context_usage_cache is not None:
                    snapshot = dict(self._context_usage_cache)
                    cache_hit = True
                else:
                    supplied_wire = wire is not None
                    projection_unverified = not supplied_wire and bool(observation.get("requires_final_wire"))
                    if wire is None:
                        wire = await asyncio.to_thread(
                            context_usage.project_display_wire, self.session.meta, self.chat_messages,
                            model_id=self.model_for_user, system=self._step_system_content,
                            tools=active_tools, primary_tokens=int(self.primary_tok or 0),
                            tools_tokens=int(self.tools_tok or 0),
                            backfill=getattr(self, "_context_backfill", True), pending=bool(self.in_dispatch),
                            primary_chars=int(self.primary_cc or 0), tools_chars=int(self.tools_cc or 0),
                            projection_model=self.main_model_for_compress,
                            inject_zwsp=bool(self.inject_zwsp_user_for_llm),
                        )
                    snapshot = await asyncio.to_thread(
                        context_usage.build_snapshot, user_id=self.user_id, conversation_id=self.conversation_id,
                        model_id=self.model_for_user, run_id=self.chat_run_id or "", request_id=self.request_id,
                        step=int((self._context_usage_request or {}).get("step") or self.step + 1),
                        meta=self.session.meta, messages=self.chat_messages,
                        wire=wire, tools=active_tools, anchor=self._context_usage_anchor, streaming=False,
                        projection_unverified=projection_unverified,
                        observation=self._context_usage_request if supplied_wire else None,
                    )
                    self._context_usage_cache_key = cache_key
                    self._context_usage_cache = dict(snapshot)
                    if supplied_wire:
                        self._context_usage_wire_snapshot = dict(snapshot)
            req_final_wire = bool(observation.get("requires_final_wire"))
            snapshot["requires_final_wire"] = req_final_wire
            if persist:
                persist_sig = (cache_key, req_final_wire) if cache_key is not None else None
                already_persisted = (
                    cache_hit
                    and not extra_meta
                    and persist_sig is not None
                    and persist_sig == getattr(self, "_context_usage_persisted_sig", None)
                )
                if already_persisted:
                    did_persist = True
                else:
                    db = getattr(self.runtime, "database", None)
                    if db is not None:
                        stored_count = await asyncio.to_thread(
                            functools.partial(db.count_messages, self.conversation_id, owner_id=self.user_id),
                        )
                        if stored_count != len(self.chat_messages):
                            # Error/finalize can run before pending messages were saved.
                            # A numeric snapshot must not certify uncommitted history.
                            snapshot.update(basis="unknown", current_tokens=None, estimated_added_tokens=None,
                                            estimated=True, reason="history_changed", streaming=False)
                        patch_payload: Dict[str, Any] = {context_usage.SNAPSHOT_KEY: snapshot}
                        if extra_meta:
                            patch_payload.update(extra_meta)
                        await self.runtime.patch_session_meta(self.session, patch_payload)
                        did_persist = True
                        if stored_count == len(self.chat_messages) and persist_sig is not None:
                            self._context_usage_persisted_sig = persist_sig
                            self._context_usage_cache = dict(snapshot)
                    self.session.meta[context_usage.SNAPSHOT_KEY] = snapshot
            public = context_usage.context_usage_for_api(
                self.session.meta, user_id=self.user_id, conversation_id=self.conversation_id,
                selected_model_id=self.model_for_user, snapshot=snapshot, live=True,
            )
            await self.emit(_ev.ProductEvent('context_usage', {
                'type': 'context_usage', 'conversation_id': self.conversation_id,
                'run_id': self.chat_run_id or '', 'context_usage': public,
            }, ensure_ascii=False))
        except Exception as exc:
            logger.debug("[%s] context usage display skipped: %s", self.request_id, type(exc).__name__)
        return did_persist

    @override
    @request_capture.capture_build_request
    async def build_request(self) -> Dict[str, Any]:
        """LLM 请求：先发"思考中"帧（inline 14486），补 llm_call_start 打点。"""
        if not self.resume_dispatch_only_this_step:
            await self.emit(_ev.ReasoningDelta(phase="start"))
        mark = self.mark_timing
        if mark is not None and not self._timing_step_emitted:
            mark("llm_call_start")
        req = await self._build_completion_kw()
        if req is None:  # pyright: ignore[reportUnnecessaryComparison] —— 兜底（生产不会为 None）：最小可发请求
            req = {"messages": self.chat_messages, "stream": True}
        # 请求即将发出：本步计时基线 + TTFT 起点。
        self._step_started_at = time.time()
        if mark is not None and not self._ts_await_marked:
            self._ts_await_marked = True
            mark("llm_call_await_start")
        return req

    def _model_tools(self) -> List[Any]:
        # Keep the private declaration out of visible_tools and package discovery.
        return [*(self.available_tools or []), reply_recommendations.TOOL_SCHEMA]

    async def _build_completion_kw(
        self, *, backfill: bool = True, compaction_retry: bool = True, context_prepared: bool = False,
    ) -> Dict[str, Any]:
        """本步 LLM completion kwargs（原基类 build_request 体）：dashscope 显式
        cache → wire 整形 → 非视觉剥图 → tool_calls 补齐归位 →
        请求落盘 → litellm model/kwargs + smart thinking → 组装。
        输入取 scratch；旁路输出（call_messages / request_params）写回 scratch。"""
        if not context_prepared:
            await self._prepare_context_for_request()
        self._context_backfill = backfill
        self._context_projection_tokens = None
        model_for_user = self.model_for_user
        available_tools = self._model_tools()
        step = self.step
        request_id = self.request_id
        conversation_id = self.conversation_id
        user_id = self.user_id
        request_start_time = (self.request_start_time or 0.0)

        # 本步 wire 的消息部分现算（框架 project_messages → 压缩投影），再套本步 system。
        # 现算而非步顶快照：续起注入（apply_answer）发生在步顶之后，快照会漏掉它 ——
        # 那正是 conv 2ab78437「resume 首步 wire 带占位、模型误判已取消」的成因。
        _sys_head: List[Dict[str, Any]] = [{"role": "system", "content": self._step_system_content}]
        projected_messages = await self.project_messages()
        wire_messages = await asyncio.to_thread(
            build_llm_messages_with_read_pages_display_stripped, projected_messages,
        )
        messages_before_context_cache = _sys_head + wire_messages
        _cm_after_dash = maybe_apply_dashscope_context_cache(
            cast(List[Mapping[str, Any]], messages_before_context_cache), model_for_user
        )
        dashscope_explicit_cache_attempted = _cm_after_dash is not messages_before_context_cache
        # reasoning 的回传协议取决于本次是否真的携带 tools。静默救回步明确禁用
        # tools，故也不能按 DeepSeek / GLM 的 tools-thinking 协议回传历史 reasoning。
        _rescue_drop_tools = bool(self.reply_rescue and self.reply_rescue.get("drop_tools"))
        call_messages = wire_assistant_messages_for_model(
            model_for_user,
            _cm_after_dash,
            has_tools=bool(available_tools) and not _rescue_drop_tools,
        )
        call_messages = strip_image_url_parts_for_nonvision_model(call_messages, model_for_user)
        call_messages = materialize_image_urls_as_base64_for_model(call_messages, model_for_user)
        call_messages = balance_tool_calls_for_wire(call_messages)
        # 静默救回注入（框架 apply_reply_rescue，wire-only）：放在全部 wire 整形
        # 之后，注入的 prefill/system 引导不被整形误伤；请求落盘日志因此也包含
        # 引导原文。除 messages 外的键是请求级覆盖（如 DeepSeek prefix completion
        # 切 beta 端点的 api_base），组装 completion_kw 后最后并入。
        _rescue_wire = self.apply_reply_rescue({"messages": call_messages})
        call_messages = _rescue_wire.pop("messages")
        _rescue_overrides = _rescue_wire
        # rescue 的 system_nudge 会追加 system：严格模板适配必须在所有注入之后，
        # token 计量之前；后续 wire budget 只裁内容，不添加消息或改变角色。
        call_messages = convert_nonfirst_system_to_user_for_local_models(call_messages, model_for_user)

        anchor_user_index = getattr(self, "_regenerate_wire_user_index", None)
        if anchor_user_index is not None:
            from agent.llm_system.responses_backend import split_instructions_and_input

            users = [message for message in call_messages if message.get("role") == "user"]
            if (len(users) != self._regenerate_wire_user_count or anchor_user_index >= len(users)
                    or not split_instructions_and_input([users[anchor_user_index]])[1]):
                raise PreflightError("重答锚点未进入模型请求。")

        # 静默救回 prefill 步不带 tools（DeepSeek prefix 与 function call 互斥；
        # 救回步的唯一目的是把正文说出来，也确实不需要工具）。
        _tools_for_request: List[Any] = [] if _rescue_drop_tools else available_tools

        # 最终 wire budget：正常情况下保存 shadow ledger；若 canonical hard-drain
        # 已失败，或最终 wire 已接近模型硬线，则对 wire 做一次有界紧急裁剪并重计。
        # 这是发送前的最后一道防线：原历史、摘要计划都不被改写。
        self._last_context_token_estimate = None
        _emergency_trimmed_fields = 0
        _budget_checked_overflow = False
        try:
            _tools_json = json.dumps(_tools_for_request, ensure_ascii=False, separators=(",", ":"))
            _tools_cc_final = len(_tools_json)
            _tools_tok_final = estimate_tokens(_tools_json)
            _canonical_projection_estimate = self._context_projection_tokens
            if _canonical_projection_estimate is None:
                _canonical_projection_estimate = combined_projection_decision_tokens(
                    self.session.meta,
                    self.primary_cc,
                    _tools_cc_final,
                    primary_system_l1_tokens=self.primary_tok,
                    tools_schema_l1_tokens=_tools_tok_final,
                    format_metadata=format_message_metadata,
                    model_id=self.main_model_for_compress or model_for_user,
                )
            def _measure_final_wire() -> Dict[str, Any]:
                return build_final_wire_token_estimate(
                    call_messages,
                    _tools_for_request,
                    system_layers=self._step_system_token_layers,
                    canonical_projection_estimate=_canonical_projection_estimate,
                )

            _final_estimate = _measure_final_wire()
            _wire_hard = verbatim_hard_max_tokens(self.main_model_for_compress or model_for_user)
            # 线上实测本地估算存在约 11% 的低估尾部；把最终 wire 闸提前到 hard 的
            # 89.5%（1M 模型约 850K），为供应商 tokenizer / wire 协议留出确定余量。
            _wire_safe = context_wire_safe_tokens(self.main_model_for_compress or model_for_user)
            _wire_total = int(_final_estimate.get("estimate_total") or 0)
            if _wire_total > _wire_safe:
                _budget_checked_overflow = True
                # 回补是可选的；先撤掉额外窗口，再考虑真正需要重新摘要的历史。
                # 这里只重建请求，尚未调用模型，不会重跑已完成的工具。
                if backfill:
                    return await self._build_completion_kw(
                        backfill=False, compaction_retry=compaction_retry, context_prepared=True,
                    )
                if compaction_retry and self.main_model_for_compress and anchor_user_index is None:
                    extra = max(0, _wire_total - _canonical_projection_estimate)
                    await self._await_compaction_pre_loop(
                        self.session.meta, self.main_model_for_compress, extra_tokens=extra,
                    )
                    return await self._build_completion_kw(
                        backfill=False, compaction_retry=False, context_prepared=True,
                    )
            _requires_emergency_trim = (
                getattr(self, "_context_hard_drain_failed", False)
                or int(_final_estimate.get("estimate_total") or 0) > _wire_safe
            )
            if _requires_emergency_trim:
                if getattr(self, "_context_policy_trace", None):
                    raise PreflightError(
                        "上下文压缩未能满足安全预算，已阻止发送；保留上一代投影和完整历史，未紧急截断指令。"
                    )
                call_messages, _emergency_trimmed_fields = emergency_trim_wire_messages(call_messages)
                _final_estimate = _measure_final_wire()
                _after = int(_final_estimate.get("estimate_total") or 0)
                logger.warning(
                    "[%s] emergency context wire trim fields=%s estimate=%s safe=%s hard=%s",
                    request_id,
                    _emergency_trimmed_fields,
                    _after,
                    _wire_safe,
                    _wire_hard,
                )
                if _after > _wire_safe:
                    raise PreflightError(
                        "本次上下文在压缩与紧急裁剪后仍超出安全预算，已阻止发送以避免模型超窗。"
                        "请缩短最近的工具输出或新开对话后重试。"
                    )
            self._last_context_token_estimate = _final_estimate
        except PreflightError:
            raise
        except Exception as _telemetry_exc:
            # 若 hard-drain 已失败，连最终计量也失败就不能再沿用原 payload；其他普通
            # telemetry 故障仍保持观测旁路语义，避免单点观测把正常对话打断。
            # getattr 防御：本 except 分支本身就是"telemetry 出岔子也不能打断正常对话"的
            # 兜底，若连读取这个标记都因构造方式特殊（如测试用 __new__ 绕过 __init__）而
            # AttributeError，就会在兜底里再抛一次异常，反而击穿这道防线——默认值 False
            # 与 __init__ 里的初始值一致，正常 runner 行为不变。
            if (getattr(self, "_context_hard_drain_failed", False) or _budget_checked_overflow
                    or anchor_user_index is not None):
                raise PreflightError(
                    "上下文压缩未能完成且无法验证最终请求预算，已阻止发送以避免模型超窗。"
                ) from _telemetry_exc
            logger.debug("[%s] final wire token telemetry skipped: %s", request_id, type(_telemetry_exc).__name__)

        # 全局开关优先：开启时全记；否则仅记录显式开启的会话。内容是解密后的明文。
        # 单会话关闭须写 False，不能删字段（运行中 meta 按合并方式刷新）。
        capture_request = request_log.FLOPS_DEBUG_LLM_LOGS or self.session.meta.get("llm_request_log") is True
        protected_agent_run = protected_reply.active_run_authorization.get() is not None
        if capture_request and not protected_agent_run:
            write_llm_request_log(
                tag=f"chat_{request_id}_step{step + 1}_stream",
                force=True,
                payload={
                    "kind": "chat_stream",
                    "request_id": request_id,
                    "conversation_id": conversation_id,
                    "user_id": user_id,
                    "step": step + 1,
                    "model": model_for_user,
                    "messages": call_messages,
                    "tools": _tools_for_request,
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
        selection = getattr(self, "_thinking_selection", None)
        _thinking_kw = selection.kwargs() if selection is not None else thinking_kwargs_smart(
            model_for_user,
            user_strength=self.thinking_strength_request,
            measured=_measured_caps,
        )
        _thk_label = (
            _thinking_kw.get("reasoning_effort")
            or self.thinking_strength_request
            or (default_thinking_strength_for_model(model_for_user, measured=_measured_caps) or "off")
        )
        logger.info(
            f"[{request_id}] {_time_offset(request_start_time)} "
            f"请求 LLM acompletion stream=True（tools={len(_tools_for_request)}，"
            f"thinking={_thk_label}）"
        )
        _completion_kw: Dict[str, Any] = {
            "model": _lm_model,
            "messages": call_messages,
            "stream": True,
            **_stream_kw,
            **_thinking_kw,
        }
        if protected_agent_run:
            _completion_kw["no-log"] = True
        if not _rescue_drop_tools:
            _completion_kw["tools"] = available_tools
        if _rescue_overrides:
            _completion_kw.update(_rescue_overrides)

        _mark_timing = self.mark_timing
        if _mark_timing is not None and not self.timing_kw_built_marked:
            self.timing_kw_built_marked = True
            _mark_timing("completion_kw_built")
        # step_timings frame (once per step) when the loop has staged the dict
        if self.step_timings is not None and not self._timing_step_emitted:
            self._timing_step_emitted = True
            await self.emit(_ev.ProductEvent('step_timings', {
                'type': 'step_timings', 'conversation_id': self.conversation_id,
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
            # 与最终 wire 对齐：静默救回会显式去掉 tools，不能继续记录候选工具数。
            "tools_count": len(_tools_for_request),
            "context_emergency_trimmed_fields": _emergency_trimmed_fields,
        }
        self.call_messages = call_messages
        self.request_params = _request_params
        # Structural evidence for repeatable failures; never log message bodies or credentials.
        logger.info("[%s] LLM_REQUEST_DIAGNOSTICS %s", self.request_id, json.dumps({
            "run_id": self.chat_run_id, "step": step + 1, "model": _lm_model,
            "continue_agent": self.continue_agent, "background_trigger": self.background_trigger,
            "max_tokens": _completion_kw.get("max_tokens"),
            "max_completion_tokens": _completion_kw.get("max_completion_tokens"),
            "messages_count": len(call_messages), "tools_count": len(_tools_for_request),
            "tail": [{
                "role": m.get("role"), "content_type": type(m.get("content")).__name__,
                "content_length": len(m.get("content") or ""),
                "tool_calls_count": len(m.get("tool_calls") or []),
                "has_tool_call_id": bool(m.get("tool_call_id")),
            } for m in call_messages[-4:]],
        }, ensure_ascii=False))
        try:
            self._context_usage_request = None
            self._context_usage_wire_snapshot = None
            self._context_usage_request = context_usage.observe_wire(
                call_messages, _tools_for_request, model_id=model_for_user,
                run_id=self.chat_run_id or "", request_id=request_id, step=step + 1, meta=self.session.meta,
                estimate=self._last_context_token_estimate,
            )
            self._context_usage_request["requires_final_wire"] = bool(
                _emergency_trimmed_fields or self.reply_rescue
                or context_usage.contains_embedded_image(call_messages)
            )
            self._context_usage_stream = context_usage.stream_estimator(model_for_user, has_tools=bool(_tools_for_request))
            self._context_usage_wire_snapshot = None
            await self._publish_context_usage(wire=call_messages, tools=_tools_for_request, persist=True)
        except Exception as exc:
            logger.debug("[%s] request usage observation skipped: %s", request_id, type(exc).__name__)
        if any(channel in (model_for_user or "") for channel in (":codex/", ":openai/", ":gemini/", ":anthropic/", ":xingchiapi/")):
            from agent.llm_system.model_identity import owner_of
            if owner_of(model_for_user) != self.user_id:
                raise ValueError("Responses native history model owner mismatch")
            # Add native items only after logging/numeric observation. No opaque blob
            # enters logs, metadata.llm, run facts, or a different provider's wire.
            native_messages = [dict(m) for m in call_messages]
            for m in native_messages:
                attach_wire_native_history(m, self._responses_history)
            _completion_kw["messages"] = native_messages
            if ":codex/" in (model_for_user or ""):
                from agent.llm_system.codex_stream import session_cache_key
                _completion_kw["prompt_cache_key"] = session_cache_key(self.user_id, self.conversation_id)
        if selection is not None and selection.service_tier is not None:
            from agent.llm_system import codex_catalog
            from agent.llm_system.responses_backend import ResponsesUpstreamError
            try:
                _, wire_tier = codex_catalog.resolve_speed_preference(
                    self.user_id, model_for_user, selection.speed_preference,
                )
            except codex_catalog.SpeedPreferenceError as exc:
                raise ResponsesUpstreamError(
                    exc.status_code, f"Codex: {exc.message}", retryable=False,
                ) from None
            if wire_tier is not None:
                _completion_kw["service_tier"] = wire_tier
        if any(channel in (model_for_user or "") for channel in (":siwc/", ":codex/")):
            from agent.llm_system.cache_diagnostics import for_request, CACHE_DIAGNOSTIC_KWARG
            probe = for_request(user_id=self.user_id, conversation_id=self.conversation_id,
                                model_id=model_for_user, run_id=self.chat_run_id or "",
                                request_id=request_id, step=step + 1)
            if probe is not None:
                _completion_kw[CACHE_DIAGNOSTIC_KWARG] = probe
        # Runtime's retry loop includes stream opening and completion validation.
        # Keep standalone callers' seam retry, but never multiply budgets here.
        _completion_kw[MANAGED_RETRY_KWARG] = getattr(self.runtime, "llm_stream_retry", None) is not None
        # Prefix completion and function declarations are mutually exclusive.
        # Keep the preceding tool-capable request as the recommendation prefix.
        if not _rescue_drop_tools:
            _completion_kw[reply_recommendations.WIRE_OBSERVER_KWARG] = self._record_recommendation_wire
        return _completion_kw

    def _record_recommendation_wire(self, request: Dict[str, Any]) -> None:
        self._recommendation_request = None
        self._recommendation_agent = None
        if not self.session.meta.get("encrypted"):
            try:
                self._recommendation_agent = protected_reply.binding(
                    redis_clients.redis_client_user, self.user_id, self.conversation_id,
                )
            except Exception:
                return
            if self._recommendation_agent is not None and (self.keys or {}).get("k_agent") is None:
                return
        messages = request["messages"]
        cleaned = {k: v for k, v in request.items() if k != "service_tier"}
        self._recommendation_request = {**cleaned, "messages": copy.deepcopy(messages)}

    async def _start_prefill_progress(self, *, emit_immediately: bool = False) -> None:
        """幂等起一个 prefill 脉冲 task：自己先收掉旧的（如果有）再建新的，调用方
        不用记得先停——on_loop_start / before_llm_call 两处调用点都直接靠这份
        幂等性，不必关心对方是否已经起过。"""
        await self._stop_prefill_progress()
        self._prefill_progress_started_mono = time.monotonic()
        if emit_immediately:
            await self._emit_prefill_progress_frame(0)
            self._prefill_progress_task = asyncio.create_task(
                self._emit_prefill_progress(initial_phase=1, sleep_first=True)
            )
        else:
            self._prefill_progress_task = asyncio.create_task(
                self._emit_prefill_progress(initial_phase=0, sleep_first=False)
            )

    @override
    async def before_llm_call(self) -> None:
        """即将调用 acompletion()、尚无任何网络 I/O 发生时，确保服务端 prefill 脉冲在跑。

        实测：acompletion() 经常要等供应商真正把响应准备好才返回（等待发生在调用
        内部，不是拿到生成器后逐 chunk 读取的过程中）——四步真实请求的
        acompletion_returned - acompletion_called 分别量到 14.6s/6.2s/3.9s/4.2s，
        而 returned 到首个 chunk 之间只有 1~10ms。

        真实长对话（19441 条消息/49.6 万 token）又测出更早的缺口：本 run 第一次
        调用本钩子之前，_assemble_run_context 那段准备（压缩检查、上下文投影、
        wire 构造与 token 估算）本身就要 ~2 秒，且完全没有任何脉冲覆盖——起点在
        before_llm_call 时用户已经干等了这 2 秒。第一步的起点现已挪到
        on_loop_start（run 刚绑定完请求事实、准备工作还没开始的最早点，见该方法），
        这里只在"这次调用不是紧跟在 on_loop_start 后面"时才起：
        - 第一步第一次尝试：on_loop_start 已经起过，_prefill_started_at_run_start
          为 True，这里跳过（不重复起，避免刚起没多久就被重置回 phase 0 的空转），
          并把标记清掉——本轮往后不管是这一步的重试、还是下一步的新调用，都要正常起。
        - 除此之外的任何情况（第 2+ 步、第 1 步的重试、on_loop_start 因故没起到——
          比如未来内部调用路径绕过它）：正常幂等起停，且立即发出带本轮 llm_call 的
          phase 0 首拍，消除无 yield 场景下后续轮心跳缺失。"""
        await self._check_bound_agent_authorization()
        self.llm_call_identity = new_call_identity(
            self.chat_run_id, self.step + 1, getattr(self, "llm_call_identity", None),
        )
        # Cancellation before usage arrives must not inherit the preceding call's usage.
        self.last_call_meta = dict(self.llm_call_identity)
        await self.emit(_ev.ProductEvent("llm_call_start", {"type": "llm_call_start"}))
        self._attempt_serial += 1
        self._attempt_active = True
        self._attempt_recorded = False
        if self._prefill_started_at_run_start:
            self._prefill_started_at_run_start = False
            return
        await self._start_prefill_progress(emit_immediately=True)

    @override
    async def on_stream_open(self) -> None:
        """prefill 脉冲已经在 on_loop_start/before_llm_call 里起了；本钩子这里无需
        再起一次（避免重复 create_task 造成的孤儿任务/双发脉冲），保留覆写只是不
        留空子给未来误读"这个钩子不存在于产品层"。"""
        return None

    async def _emit_compaction_activity(self, running: bool) -> None:
        self._compaction_activity_visible = running
        kind = "context_compaction_activity"
        await self.emit(_ev.ProductEvent(kind, {"type": kind, "running": running}))

    async def _watch_compaction_activity(self) -> None:
        heartbeat_at = 0.0
        loop = asyncio.get_running_loop()
        while True:
            running = automatic_compaction_running(self.conv_key)
            now = loop.time()
            if running != self._compaction_activity_visible or (running and now >= heartbeat_at):
                await self._emit_compaction_activity(running)
                heartbeat_at = now + 0.5
            await asyncio.sleep(0.1)

    async def _stop_compaction_activity(self) -> None:
        task = getattr(self, "_compaction_activity_task", None)
        if task is not None:
            self._compaction_activity_task = None
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("Context compaction activity observer failed")
        if getattr(self, "_compaction_activity_visible", False):
            await self._emit_compaction_activity(False)

    async def _emit_prefill_progress_frame(self, phase: int) -> None:
        started = getattr(self, "_prefill_progress_started_mono", None)
        elapsed_ms = max(0, int((time.monotonic() - started) * 1000)) if started is not None else 0
        await self.emit(_ev.ProductEvent("prefill_progress", {
            "type": "prefill_progress",
            "phase": phase,
            "text": PREFILL_PROGRESS_TEXTS[phase],
            "elapsed_ms": elapsed_ms,
        }, ensure_ascii=False))

    async def _emit_prefill_progress(self, *, initial_phase: int = 0, sleep_first: bool = False) -> None:
        """按服务器定义的四态文本发轻量事件，直到本 attempt 收到首个实质输出。"""
        phase = initial_phase % len(PREFILL_PROGRESS_TEXTS)
        interval = max(
            0.001,
            float(
                getattr(self, "_prefill_progress_interval_seconds", PREFILL_PROGRESS_INTERVAL_SECONDS)
            ),
        )
        if sleep_first:
            await asyncio.sleep(interval)
        while True:
            await self._emit_prefill_progress_frame(phase)
            phase = (phase + 1) % len(PREFILL_PROGRESS_TEXTS)
            await asyncio.sleep(interval)

    async def _stop_prefill_progress(self) -> None:
        """取消并回收本 Runner 的 prefill task；可安全重复调用。"""
        task = getattr(self, "_prefill_progress_task", None)
        self._prefill_progress_task = None
        self._prefill_progress_started_mono = None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    def _record_llm_attempt(self, outcome: str, exc: Optional[BaseException] = None) -> None:
        if self._attempt_recorded:
            return
        self._attempt_recorded = True
        self._attempt_active = False
        evidence = getattr(exc, "response_diagnostics", None) if exc is not None else None
        if not isinstance(evidence, dict):
            evidence = self._attempt_evidence
        evidence = cast(Dict[str, Any], evidence)
        # Raw Responses counts distinguish absent usage from converter defaults.
        raw = evidence["usage"] if "usage" in evidence else self._last_stream_usage_raw
        usage = safe_usage(raw)
        if self.usage_session is not None:
            accounted = self._last_step_usage
            if accounted is None:
                accounted = parse_usage_mapping(usage) if usage else None
            self.usage_session.add_step(self.model_for_user or "", accounted)
        record: Dict[str, Any] = {
            "run_id": self.chat_run_id, "step": self.step + 1,
            "attempt": self._attempt_serial, "retries": self._step_retry_count,
            "outcome": outcome, "model": self.model_for_user,
            "finish_reason": self._stream_finish_reason, "usage": usage or None,
            "response": evidence if active_agent_run_crypto.get() is None else {},
        }
        logger.info("[%s] LLM_ATTEMPT_END %s", self.request_id, json.dumps(record, ensure_ascii=False))
        if outcome != "completed":
            self._step_failed_attempts.append(record)
            self._step_failed_attempts = self._step_failed_attempts[-8:]

    @override
    async def validate_stream_completion(self, acc: StreamAccumulator) -> None:
        await self._check_bound_agent_authorization()
        await self._stop_prefill_progress()
        if self.run.stop_requested:
            return
        calls = acc.tool_calls()
        if self._attempt_hosted and not acc.text.strip() and not any(c.function.name for c in calls):
            self._record_llm_attempt("hosted_without_answer")
            raise UnusableLLMResponseError(f"模型已开始服务端工具，但未返回可展示回答；为避免重复执行，本次未自动重试。诊断请求 ID：{self.request_id}")
        if acc.text.strip() or acc.reasoning.strip() or any(c.function.name for c in calls):
            return  # Visible reasoning-only replies still use the existing rescue.
        logger.error("[%s] LLM_STEP_END %s", self.request_id, json.dumps({
            "run_id": self.chat_run_id, "step": self.step + 1, "empty": True,
            "content_chars": len(acc.text), "reasoning_chars": len(acc.reasoning),
            "tool_calls": len(calls), "finish_reason": self._stream_finish_reason,
            "usage": safe_usage(self._last_stream_usage_raw)}, ensure_ascii=False))
        self._record_llm_attempt("unusable" if self._attempt_visible or calls else "empty")
        request = f"诊断请求 ID：{self.request_id}"
        if self._attempt_hosted:
            raise UnusableLLMResponseError(f"模型已开始服务端工具，但未返回可展示回答；为避免重复执行，本次未自动重试。{request}")
        if self._attempt_visible or calls:
            raise UnusableLLMResponseError(f"模型返回了不完整或不可用的内容/工具调用；已输出的尝试不作空响应重放。{request}")
        self._empty_completion_count += 1
        prefix = "模型返回空响应，未收到可展示正文、思考摘要或工具调用"
        if self._step_retry_count:
            prefix = (f"模型连续返回空响应，已重试{self._step_retry_count}次"
                if self._empty_completion_count == self._step_retry_count + 1
                else f"模型本次返回空响应，本步已重试{self._step_retry_count}次")
        items = cast(List[Any], self._attempt_evidence.get("output_items") or [])
        opaque = any(isinstance(v, dict) and bool(cast(Dict[str, Any], v).get("encrypted_chars", 0)) for v in items)
        note = "（上游返回了不可展示的推理状态，不等于没有生成 token）" if opaque else ""
        raise EmptyLLMResponseError(f"{prefix}{note}。{request}",
            retryable=self._empty_completion_count < 3 and self._step_retry_count < 2)

    @override
    async def on_stream_end(self) -> None:
        """流结束：本步 usage 记账 + assistant 消息的 metadata.llm。"""
        await self._stop_prefill_progress()
        if self.reasoning_started_ts is not None and self.reasoning_ended_ts is None:
            self.reasoning_ended_ts = time.monotonic()
        _usage_raw = self._last_step_usage
        usage: Optional[Mapping[str, Any]] = (
            cast(Mapping[str, Any], _usage_raw)
            if isinstance(_usage_raw, Mapping)
            else None
        )
        model = self.model_for_user or ""
        self._record_llm_attempt("completed")
        mark = self.mark_timing
        timings: Dict[str, Any] = self.step_timings or {}
        if not self._ts_step_end_marked and (
            "first_text_chunk" in timings or "first_stream_chunk" in timings
        ):
            self._ts_step_end_marked = True
            if mark:
                mark("step_end")
        _context_estimate = self._last_context_token_estimate
        if isinstance(_context_estimate, dict):
            try:
                _usage_prompt = int(usage.get("prompt_tokens") or 0) if usage else 0
                _context_estimate = with_provider_prompt_delta(
                    _context_estimate,
                    _usage_prompt,
                )
            except (TypeError, ValueError):
                _context_estimate = None
        self.last_call_meta = build_llm_call_meta(
            model=model,
            usage=usage,
            cache_stats=extract_context_cache_stats_from_usage(self._last_stream_usage_raw),
            finish_reason=self._stream_finish_reason,
            step=self.step + 1,
            duration_s=time.time() - (self._step_started_at or time.time()),
            request_params=self.request_params,
            time_to_first_token_ms=(self.compute_ttft_ms or (lambda: 0))(),
            thinking_time_ms=(self.compute_thinking_ms or (lambda: None))(),
            text_generation_ms=(self.compute_text_generation_ms or (lambda: 0))(),
            context_token_estimate=_context_estimate,
        )
        if self.llm_call_identity:
            self.last_call_meta.update(self.llm_call_identity)
            await self.emit(_ev.ProductEvent("llm_call_end", {
                "type": "llm_call_end", "metadata": {"llm": dict(self.last_call_meta)},
            }))
        if self._context_usage_request is not None:
            anchor = context_usage.anchor_with_usage(self._context_usage_request, self._last_stream_usage_raw)
            if anchor is not None:
                self._context_usage_anchor = anchor
                self._context_usage_initialized = True
            await self._publish_context_usage(partial=True, stream_complete=True)
        empty = not (self.assistant_text or "").strip() and not (self.reasoning_text or "").strip() and not self.tool_calls
        record = {
            "run_id": self.chat_run_id, "step": self.step + 1, "model": model,
            "finish_reason": self._stream_finish_reason, "usage": usage,
            "content_chars": len(self.assistant_text or ""),
            "reasoning_chars": len(self.reasoning_text or ""), "tool_calls": len(self.tool_calls),
            "empty": empty,
        }
        (logger.error if empty else logger.info)(
            "[%s] LLM_STEP_END %s", self.request_id, json.dumps(record, ensure_ascii=False),
        )
        if self._step_failed_attempts:
            cast(Dict[str, Any], self.last_call_meta)["retry_attempts"] = list(self._step_failed_attempts)

    @override
    async def after_tool(self, call: Any, result: Any) -> Any:
        """结果整形（终端折叠归一 + agent_blocks 兜底 + pending_question staging）
        + subagent duration_seconds + ask 桥接续接。"""
        tool_name = call.function.name
        if tool_name in ("subagent_start", "subagent_continue") and isinstance(result, dict):
            receipt = cast(Dict[str, Any], result)
            args: Dict[str, Any] = self.parsed_tool_args or {}
            track = receipt.get("track") or args.get("track")
            if (track == "notify" and receipt.get("success") is not False and receipt.get("ok") is not False
                    and receipt.get("deduped") is not True and not receipt.get("pending_question")):
                cloud = receipt.get("agent_type") in ("flops", "grok")
                identifier = receipt.get("session_id" if cloud else "task_id")
                if isinstance(identifier, str) and identifier:
                    self._recommendation_background_tasks.add(("cloud" if cloud else "executor", identifier))
        # ── 原基类 after_tool 体：终端结果归一 + 子 agent 提问桥接 staging ──
        acc_partial = self.acc_partial
        if isinstance(result, dict) and tool_name in (
            "local_exec_command",
            "local_cursor_agent",
            "local_claude_agent",
            "local_codex_agent",
            "subagent_start",
            "subagent_continue",
        ):
            result = cast(Dict[str, Any], result)
            _raw_stream_stdout = cast(Dict[str, Any], acc_partial).get("stdout") if isinstance(acc_partial, dict) else None
            result = await asyncio.to_thread(
                finalize_exec_terminal_result, result, raw_stream_stdout=_raw_stream_stdout,
            )
            if tool_name in ("subagent_start", "subagent_continue") and isinstance(result, dict):
                result = cast(Dict[str, Any], result)
                # 终态可能省略流式 meta 中的模型；落库和 SSE 都保留在 result.model。
                if not str(result.get("model") or "").strip() and isinstance(acc_partial, dict):
                    _stream_model = cast(Dict[str, Any], acc_partial).get("model")
                    if isinstance(_stream_model, str) and _stream_model.strip():
                        result["model"] = _stream_model.strip()
                if not result.get("agent_blocks") and isinstance(acc_partial, dict):
                    acc_partial = cast(Dict[str, Any], acc_partial)
                    _ab = acc_partial.get("agent_blocks")
                    if isinstance(_ab, list) and _ab:
                        result["agent_blocks"] = _ab

            # pending_question staging：子 agent 的 AskUserQuestion 是被我们主动打断的
            # "提问"，不是失败。抹平该工具块的失败态（不显示红「失败」），然后 staging
            # 下一步自动桥接（auto_ask / auto_continue）。
            if tool_name in ("subagent_start", "subagent_continue") and isinstance(result, dict):
                result = cast(Dict[str, Any], result)
                if result.get("pending_question") and isinstance(result.get("agent_blocks"), list):
                    for _b in result["agent_blocks"]:
                        if isinstance(_b, dict):
                            _b = cast(Dict[str, Any], _b)
                            if _b.get("type") == "tool" and str(_b.get("tool_name") or "") == "AskUserQuestion":
                                _b["result"] = {"stdout": "", "success": True}
                                _b["status"] = "completed"
                    # 触发下一步自动桥接：不经 LLM 直接替 agent 注入 ask_user_question
                    _pq_obj = result.get("pending_question")
                    _pq_qs = cast(Dict[str, Any], _pq_obj).get("questions") if isinstance(_pq_obj, dict) else None
                    _pq_sid = str(result.get("session_id") or "").strip()
                    if isinstance(_pq_qs, list) and _pq_qs and _pq_sid:
                        self.auto_ask_pending_questions = _pq_qs
                        # 记住是哪个子 agent 会话在等答案，供答完后自动 subagent_continue 回传
                        _parsed_tool_args: Dict[str, Any] = self.parsed_tool_args or {}
                        self.bridge_subagent_ctx = {
                            "agent_type": str(
                                _parsed_tool_args.get("agent_type")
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
            result = cast(Dict[str, Any], result)
            result.setdefault("duration_seconds", round(time.time() - t0, 1))
        # 桥接收尾（内联 15986 同源）：替子 agent 转呈的提问答完 → 下一步自动 subagent_continue
        if tool_name == "ask_user_question" and self.bridge_subagent_ctx:
            if isinstance(result, dict):
                result = cast(Dict[str, Any], result)
                if result.get("status") == "answered":
                    self.auto_continue_subagent = {
                        **self.bridge_subagent_ctx,
                        "answers": result.get("answers"),
                    }
            self.bridge_subagent_ctx = None
        return cast(Any, result)

    @override
    async def on_loop_start(self) -> None:
        """框架 drive() 在 loop() 之前调：**本轮开场**（loop 外壳消融第 2 步，原外壳开场段
        原样迁此）—— 请求事实绑定 → TTS 合成器 → prelude 帧 → pre-loop 装配
        （``_assemble_run_context``：标题/ZWSP 事实、bound_agent、system 预建与尺寸、压缩、
        入口 drain）→ 模型 / 用量追踪 / 代理环境（跨越整个循环，挂 self，
        ``_reset_step_contexts`` 幂等撤掉）。这里抛异常不经 loop 外壳：框架 ``drive`` 记
        FAILED、经 ``describe_error`` 发 Error。"""
        self._bind_request_facts()
        if getattr(self, "_interaction_resume_noop", False):
            return
        if context_compress_enabled():
            self._compaction_activity_task = asyncio.create_task(self._watch_compaction_activity())
        # prefill 脉冲起点：run 刚绑完请求事实、_assemble_run_context 那段准备
        # （压缩检查、上下文投影、wire 构造与 token 估算，长对话下实测能到 ~2 秒）
        # 还没开始，是本轮能拿到的最早时机——比 before_llm_call（进 LLM 调用前）
        # 提前了整段准备期。标记见 before_llm_call：它据此判断第一次调用是不是紧跟
        # 在这里后面，不重复起。
        await self._start_prefill_progress()
        self._prefill_started_at_run_start = True
        request_id = self.request_id
        request_start_time = self.request_start_time
        # 服务端驱动 TTS：本 run 的合成器（懒启动；无音频订阅者 / 未配置 / 出错则
        # 自停用，绝不连火山也绝不触碰 LLM 生成）。feed()/finish() 同步非阻塞。
        try:
            from subsystems.tts_system.audio_broker import make_run_synthesizer
            self.tts_synth = make_run_synthesizer(
                self.user_id, self.conversation_id, self.chat_run_id,
                k_conv=(self.keys or {}).get("k_conv"),
            )
        except Exception:
            self.tts_synth = None
        for _pc in self._prelude_frames():
            await self.emit(_pc)
        # ── pre-loop 装配：标题/ZWSP 事实、bound_agent、压缩、入口 drain ──
        await self._assemble_run_context()
        self._tool_origin_device_id()
        conversation = self.session.meta

        model_for_user = self._run_model()
        self.model_for_user = model_for_user
        usage_session = ConversationUsageTracker(MODEL_PRICE_REFERENCE)
        self.usage_session = usage_session
        self._usage_ctx_token = set_conversation_usage_tracker(usage_session)
        # 主对话与管理端能力测试共用 agent.llm_system.proxy_config.llm_proxy_env_for_model：
        # OpenRouter 等走代理避区域锁；MiniMax / DashScope / DeepSeek / BoundlessAI 直连。
        self._llm_proxy_ctx = llm_proxy_env_for_model(model_for_user) if model_for_user else None
        if self._llm_proxy_ctx is not None:
            self._llm_proxy_ctx.__enter__()
        logger.info(f"[{request_id}] {_time_offset(request_start_time)} ========== 开始生成响应 ==========")
        logger.info(f"[{request_id}] {_time_offset(request_start_time)} 使用模型: {model_for_user or '(direct-subagent: none)'}")

        # Direct slash subagent runs execute the local CLI directly with 0 main-LLM calls,
        # so users without any configured main-LLM API key / subscription MUST NOT be blocked.
        _direct_no_llm_run = self._is_direct_subagent_run_pending()

        # ── 门槛（loop 外壳消融第 4 步：曾是发 Error 帧后 return DONE，现抛 PreflightError →
        #    框架 drive 记 FAILED、经 describe_error 原文发 Error 帧；store 里如实记 failed）──
        # 无可用模型：用户没在 allowlist 页配置任何供应商 key，也不在官方套餐订阅组
        if not _direct_no_llm_run:
            if not model_for_user or not str(model_for_user).strip():
                logger.error(f"[{request_id}] {_time_offset(request_start_time)} 无可用模型（用户未配 key 且非订阅）")
                raise PreflightError("当前没有可用模型。请到「设置 → 模型」为某个供应商配置你自己的 API Key，或联系管理员加入股东订阅。")
            # 检查当前模型对应供应商的凭据是否已就绪（BYOK：用户自配 key；官方套餐：后台订阅 key；
            # SIWC：用户 OAuth 令牌，取用时可能触发同步刷新，故丢线程池别钉死事件循环）
            _api_key = await asyncio.to_thread(get_litellm_api_key, model_for_user)
            if not _api_key or not str(_api_key).strip():
                logger.error(f"[{request_id}] {_time_offset(request_start_time)} 凭据未就绪（模型: {model_for_user}）")
                raise PreflightError(missing_api_key_message(model_for_user))

        # ── 入场帧：标题 / 上下文投影 ──
        if self.stream_initial_title is not None:
            await self.emit(_ev.ProductEvent('conversation_title', {'type': 'conversation_title', 'title': self.stream_initial_title, 'conversation_id': self.conversation_id}))
        # 上下文环：此处 messages 已用 K_conv 解成真明文（chat_stream 加密分支
        # set_active_kconv → 装载解密），是算投影的**唯一正确时机**。GET 只读路径
        # 无钥匙、content 是占位符，那条已不再产出投影。客户端缓存此真投影并覆盖。
        try:
            _proj_conv = dict(conversation)
            _proj_conv["messages"] = self.chat_messages
            # to_thread：上下文环 L1 投影（含 repair 第 3 遍 + 计数）是同步 CPU；丢线程池。
            _proj_l1: Dict[str, Any] = await asyncio.to_thread(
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
            # 立即窄写 Redis 根 meta + SQLite，避免末尾 load_meta 将旧快照盖回内存。
            try:
                _proj_snap = {k: v for k, v in _proj_l1.items() if k != "plaintext_available"}
                _proj_snap["as_of"] = datetime.now(timezone.utc).isoformat()
                conversation["context_projection_snapshot"] = _proj_snap
                _proj_l1["as_of"] = _proj_snap["as_of"]
                _db = getattr(self.runtime, "database", None)
                if _db is not None:
                    await self.runtime.patch_session_meta(
                        self.session, {"context_projection_snapshot": _proj_snap},
                    )
            except Exception:
                pass
            await self.emit(_ev.ProductEvent('context_projection_l1', {'type': 'context_projection_l1', 'conversation_id': self.conversation_id, 'context_projection_l1': _proj_l1}, ensure_ascii=False))
        except Exception as _proj_emit_err:
            logger.debug(
                f"[{request_id}] context_projection_l1 SSE emit failed: {_proj_emit_err}"
            )

        # 工具调用循环（见 README How the system works）— 框架 Runner.loop() 驱动 run_step
        logger.info(f"[{request_id}] {_time_offset(request_start_time)} 开始工具调用循环")
        if self.run is not None and _executor_inflight_cancel is not None:  # pyright: ignore[reportUnnecessaryComparison] —— 框架基类 self.run 构造后恒非 None，保留防御式判断不做控制流精简
            # 打断传播到在途工具执行：stop 生效即对执行端下发 cancel_tool。
            _uid, _cid = self.user_id, self.conversation_id
            self.run.on_stop(lambda: _executor_inflight_cancel(_uid, _cid))

    @override
    def describe_error(self, exc: BaseException) -> str:
        """框架 drive() 在 finalize 之前调：把本轮失败翻成用户可读文案（Error 帧的 message）。
        门槛失败（PreflightError）原文即文案；其余经 llm_system.error_reporting 归类（额度 /
        模型不存在 / 上下文超长……），诊断字段与堆栈只进日志。文案记在 self._error_message
        供 finalize 的失败推送用。"""
        _pfx = f"[{self.request_id}] {_time_offset(self.request_start_time)} "
        if isinstance(exc, PreflightError):
            self._error_message = str(exc)
            return self._error_message
        if active_agent_run_crypto.get() is not None:
            self._record_llm_attempt("failed", exc)
            logger.warning("%s protected run failed (%s)", _pfx, type(exc).__name__)
            self._error_message = "受保护的本轮未完成，请重试。"
            return self._error_message
        from . import context_policy
        if context_policy.is_explicit_context_overflow(exc):
            self._record_llm_attempt("failed", exc)
            recovery = self._context_overflow_recovery_status or "not_retried"
            error_msg, category = _err_report.context_overflow_user_message(recovery)
            logger.warning(
                "%s错误归类: %s recovery=%s compaction=%s — %s",
                _pfx,
                category,
                recovery,
                self._context_overflow_compaction_outcome or "none",
                error_msg.splitlines()[0],
            )
            self._error_message = error_msg
            return error_msg
        self._record_llm_attempt("failed", exc)
        if isinstance(exc, UnusableLLMResponseError):
            self._error_message = str(exc)
            logger.error("[%s] 错误归类: empty_or_unusable_completion — %s", self.request_id, self._error_message)
            return self._error_message
        import traceback
        # 诊断字段抽取与文案归类都是纯函数，见 llm_system.error_reporting
        logger.error(f"{_pfx}========== 发生错误 ==========")
        for _line in _err_report.diagnostic_lines(exc):
            logger.error(_pfx + _line)
        logger.error(f"{_pfx}错误堆栈:")
        traceback.print_exc()
        error_msg, _err_category = _err_report.classify_user_facing_error(str(exc), self.model_for_user)
        _log = logger.warning if _err_report.is_expected_category(_err_category) else logger.error
        _log(f"{_pfx}错误归类: {_err_category} — {error_msg.splitlines()[0]}")
        self._error_message = error_msg
        return error_msg

    def _reset_step_contexts(self) -> None:
        """撤掉 on_loop_start 装上的用量 contextvar 与 LLM 代理环境。幂等：loop 外壳收尾与
        finalize 都调（开场抛异常时外壳不跑，靠 finalize 兜住，不然 contextvar / 代理环境泄漏）。"""
        tok = getattr(self, "_usage_ctx_token", None)
        if tok is not None:
            self._usage_ctx_token = None
            try:
                reset_conversation_usage_tracker(tok)
            except Exception:
                pass
        ctx = getattr(self, "_llm_proxy_ctx", None)
        if ctx is not None:
            self._llm_proxy_ctx = None
            try:
                ctx.__exit__(None, None, None)
            except Exception:
                pass

    @override
    async def on_event(self, event: Any) -> Any:
        """流事件透传，在首个实质 chunk / 首个正文处发流式计时帧。"""
        tname = type(event).__name__
        if tname in ("TextDelta", "ReasoningDelta", "ToolCallStarted", "ToolCallArgsDelta"):
            if not self._timing_stream_emitted and self.timings_stream is not None:
                self._timing_stream_emitted = True
                await self.emit(_ev.ProductEvent('step_timings_stream', {
                    'type': 'step_timings_stream', 'conversation_id': self.conversation_id,
                    'run_id': (self.chat_run_id or ""), 'timings': self.timings_stream,
                }))
        if tname == "TextDelta" and not self._timing_final_emitted and self.timings_final is not None:
            self._timing_final_emitted = True
            await self.emit(_ev.ProductEvent('step_timings_final', {
                'type': 'step_timings_final', 'conversation_id': self.conversation_id,
                'run_id': (self.chat_run_id or ""), 'timings': self.timings_final,
            }))
        # Per-chunk context publishing stays disabled. on_chunk only counts new
        # delta characters; numeric usage correction runs once at stream completion.
        return event

    @override
    async def on_tool_executing(self, call: Any, index: int) -> None:
        """产品 tool_start 帧 + 流打开 ToolResultDelta（紧随 ToolExecuting 之后）。"""
        tts = self.tts_synth
        if tts is not None and hasattr(tts, "next_block"):
            try:
                tts.next_block()
            except Exception:
                pass
        tool_name = call.function.name
        from agent.tools.computer_use_visual_lifecycle import (
            clear_run as clear_computer_use_visual_run,
            is_computer_use_tool,
        )
        if not is_computer_use_tool(tool_name):
            await clear_computer_use_visual_run(
                self.user_id,
                self.chat_run_id or "",
                "other_tool",
                conversation_id=self.conversation_id,
            )
        if not str(tool_name).startswith("local_browser_"):
            from agent.tools.browser_visual_lifecycle import clear_run
            await clear_run(self.user_id, self.chat_run_id or "", "other_tool")
        tool_args_text = self.tool_args_text
        if tool_args_text is None:
            _ta = getattr(call.function, "arguments", "")
            tool_args_text = _ta if isinstance(_ta, str) else json.dumps(_ta, ensure_ascii=False)
        await self.emit(_ev.ProductEvent('tool_start', {
            'type': 'tool_start', 'tool_name': tool_name,
            'arguments': tool_args_text, 'index': index,
        }))
        # 打断快照用的原始输出累积器：本槽从零攒，emit 里每收到一条 ToolResultDelta 合并一次
        self._active_tool_index = index
        self._tool_started_at = time.time()
        self.acc_partial = {}
        await self.emit(_ev.ToolResultDelta(index, {'set': {}}))

    def _reset_stream_state(self) -> None:
        """本步产品自维护状态归零（正文/思考/tool_call 分片本身不在此列——那是框架
        ``self.stream_acc`` 的活儿，重试时框架自己在 ``stream_llm`` 换新的
        ``StreamAccumulator`` 并重赋 ``self.stream_acc``，不需要这里插手）。
        步顶（``_prepare_step``）与中途重发（``on_llm_stream_retry``）共用这一份清单。

        计时打点不在此列（步顶另行复位；重试时刻意保留，见 on_llm_stream_retry）。
        """
        self.reasoning_started_ts = None
        self.reasoning_ended_ts = None
        self._stream_finish_reason = None
        self._last_step_usage = None
        self._last_stream_usage_raw = None
        self._responses_items = []
        self._responses_display = []
        self._context_usage_stream = context_usage.stream_estimator(
            self.model_for_user or "", has_tools=bool(self.available_tools))
        self._attempt_evidence = {}
        self._attempt_visible = self._attempt_hosted = self._attempt_recorded = False

    @override
    async def on_llm_steer(self) -> None:
        """Discard only the replaced attempt, after its HTTP stream has closed.

        Durable admission and frozen thinking selection use append_arrivals's
        existing path. No fake assistant, retry budget or provider usage is added.
        """
        await self._stop_prefill_progress()
        if self._attempt_active:
            self._record_llm_attempt("steer_cancelled")
        self._reset_stream_state()
        self.last_call_meta = None
        self._context_usage_request = None
        await self.emit(_ev.ProductEvent('llm_attempt_reset', {
            'type': 'llm_attempt_reset', 'reason': 'steer', 'scope': 'reasoning',
        }))
        arrivals = self._step_arrivals
        self._step_arrivals = []
        await self.persist()
        for message in arrivals:
            # Durable delivery also appends model context (resource and attachment hints).
            if message.get('isMeta'):
                continue
            fields = cast(Dict[str, Any], message.get('metadata') or {})
            await self.emit(_ev.ProductEvent('user_injection', {
                'type': 'user_injection', 'content': message.get('content'),
                'arrival': 'injection', 'metadata': fields,
                '_msg_id': message.get('_msg_id'),
                'client_msg_id': fields.get('client_msg_id'),
            }, ensure_ascii=False))
        # build_request now recalculates the next-wire projection and observation
        # using the admitted history, bound model and original per-input effort.

    def _provider_overflow_replay_is_safe(self, acc: StreamAccumulator) -> bool:
        """Whether this failed attempt has no visible output or tool side effect."""
        if (
            self._attempt_visible
            or self._attempt_hosted
            or self.in_dispatch
            or self._steer_output_started
            or bool(self._responses_display)
            or bool(getattr(self, "tool_calls", []))
        ):
            return False
        try:
            return not acc.text and not acc.reasoning and not acc.tool_calls()
        except Exception:
            # Malformed partial tool state is evidence, not permission to replay.
            return False

    @request_capture.capture_compaction_schedule
    async def _force_compaction_after_provider_overflow(self) -> str:
        """Persist current facts, force one atomic generation, then refresh it."""
        model = self.main_model_for_compress or self.model_for_user
        if not model:
            return "skip:missing_model"
        self.session.meta["messages"] = self.chat_messages
        await self._sync_messages_and_touch()
        outcome = await run_forced_compaction_exclusive(
            user_id=self.user_id,
            conversation_id=self.conversation_id,
            redis_client=redis_clients.redis_client_user,
            redis_key=self.conv_key,
            main_model_id=model,
            primary_system_l1_chars=self.primary_cc,
            tools_schema_l1_chars=self.tools_cc,
            primary_system_l1_tokens=self.primary_tok,
            tools_schema_l1_tokens=self.tools_tok,
            request_id=f"{self.request_id}:provider-overflow-step-{self.step + 1}",
            trigger_reason="provider_context_overflow",
        )
        if outcome.startswith("ok:"):
            from . import context_policy
            refreshed = await asyncio.to_thread(
                context_policy.refresh,
                self.user_id,
                self.conversation_id,
                self.session.meta,
            )
            if not refreshed:
                return "skip:compaction_state_unavailable"
        return outcome

    @override
    async def recover_llm_failure(
        self, exc: BaseException, acc: StreamAccumulator, attempt: int,
    ) -> Optional[Dict[str, Any]]:
        """One-shot recovery for a provider-confirmed underestimated context."""
        from . import context_policy

        if getattr(self, "_regenerate_anchor", None) is not None:
            return None
        if not context_policy.is_explicit_context_overflow(exc):
            return None
        if self._context_overflow_recovery_attempted:
            self._context_overflow_recovery_status = "retried"
            return None
        if not self._provider_overflow_replay_is_safe(acc):
            self._context_overflow_recovery_status = "unsafe_after_output"
            return None

        # Mark before any await: cancellation or an exception cannot reopen the
        # recovery budget and trigger another paid summary call.
        self._context_overflow_recovery_attempted = True
        await self._stop_prefill_progress()
        self._record_llm_attempt("context_overflow", exc)
        try:
            outcome = await self._force_compaction_after_provider_overflow()
        except asyncio.CancelledError:
            raise
        except Exception as recovery_exc:
            self._context_overflow_recovery_status = "compaction_failed"
            self._context_overflow_compaction_outcome = type(recovery_exc).__name__
            logger.warning(
                "[%s] provider context overflow compaction raised: %s",
                self.request_id,
                type(recovery_exc).__name__,
            )
            return None

        self._context_overflow_compaction_outcome = outcome
        if not outcome.startswith("ok:"):
            self._context_overflow_recovery_status = "compaction_failed"
            logger.warning(
                "[%s] provider context overflow compaction refused: %s",
                self.request_id,
                outcome,
            )
            return None

        # Nothing from the rejected attempt was visible, so no client rollback
        # frame is needed.  Reset only attempt-local accounting and rebuild the
        # wire from the newly committed generation.  Do not run another compaction
        # from this rebuild: the provider-overflow recovery budget is exactly one.
        self._reset_stream_state()
        self.last_call_meta = None
        self._context_usage_request = None
        self._context_hard_drain_failed = False
        try:
            rebuilt = await self._build_completion_kw(
                backfill=True,
                compaction_retry=False,
                context_prepared=True,
            )
        except asyncio.CancelledError:
            raise
        except Exception as rebuild_exc:
            self._context_overflow_recovery_status = "rebuild_failed"
            logger.warning(
                "[%s] provider context overflow request rebuild failed: %s",
                self.request_id,
                type(rebuild_exc).__name__,
            )
            return None
        self._context_overflow_recovery_status = "retried"
        return rebuilt

    @override
    async def on_llm_stream_retry(self, attempt: int, exc: BaseException, partial_text: str) -> None:
        """流中途断开即将整步重发（kernel Issue #6）：复位半截下游状态。

        重发的流会从零重新产出本步内容，这里把 attempt-1 已经弄脏的东西归零：
        流累积态（``_reset_stream_state``：正文 / 思考 / 半截 tool_call 分片 /
        usage / finish_reason）+ TTS。TTS 没有「清缓冲续用」接口，只能 abort 整个
        合成器 —— 本 run 后续不再续播（半截音频作废）；「abort 后重建合成器续播」
        留作后续改进。
        计时打点不复位：step_timings 记的是本步整体，重试耗时不污染首次 TTFT。
        """
        await self._stop_prefill_progress()
        self._record_llm_attempt("retry", exc)
        self._step_retry_count = attempt
        # Web and Desktop already understand this idempotent step rollback;
        # keep llm_retrying for retry status and older clients as well.
        await self.emit(_ev.ProductEvent("v2_step_rollback", {"type": "v2_step_rollback"}))
        self._reset_stream_state()
        # A cancellation during retry backoff must not persist the discarded attempt.
        self.stream_acc = None
        tts = self.tts_synth
        if tts is not None:
            try:
                tts.abort()
            except Exception:
                logger.exception(f"[{self.request_id}] llm stream retry: tts abort failed")
            self.tts_synth = None
        if self.call_messages:
            await self._publish_context_usage(wire=self.call_messages)

    @override
    async def on_chunk(self, chunk: StreamChunk) -> None:
        """四型 ``StreamChunk``：计时打点 / usage 捕获 / TTS 喂流。正文/思考/tool_call
        分片的**累积**交给框架 ``self.stream_acc``（活体 ``StreamAccumulator``），这里不再
        另起一份——历史上确实起过一份（供打断快照读"目前攒到哪了"），两份各自维护、
        真出过一次漂移事故；现在打断快照直接读 ``self.stream_acc``。

        一帧供应商 chunk 会被 ``agent.llm_system.stream_chunks`` 拆成 0..N 个四型 chunk
        （同帧带正文 + 并行工具分片 + 终止信息是常态），所以本钩子一帧可能被调多次：
        这里所有打点都**按通道各自幂等**，不能再靠"一帧调一次"的假设。
        """
        await self._check_bound_agent_authorization()
        # Only new fragments enter numeric counters. No accumulated string, history,
        # schema or serialization work in the counters.
        counter = self._context_usage_stream
        if counter is not None:
            try:
                if isinstance(chunk, (TextStreamChunk, ReasoningStreamChunk)):
                    counter.feed(chunk.text, reasoning=isinstance(chunk, ReasoningStreamChunk))
                elif isinstance(chunk, ToolCallStreamChunk):
                    counter.feed(chunk.name or "")
                    counter.feed(chunk.arguments_delta or "")
            except Exception:
                self._context_usage_stream = None
        if isinstance(chunk, (TextStreamChunk, ReasoningStreamChunk)) and chunk.text:
            self._attempt_visible = True
        if isinstance(chunk, ToolCallStreamChunk) and (chunk.id or chunk.name or chunk.arguments_delta):
            self._attempt_visible = True
        if isinstance(chunk, ReasoningEvidenceFinishChunk):
            self._attempt_evidence = dict(chunk.response_diagnostics)
            if not self._attempt_evidence and chunk.encrypted_content_chars:
                self._attempt_evidence = {"output_items": [{"type": "reasoning", "encrypted_chars": chunk.encrypted_content_chars}]}
        if isinstance(chunk, ProviderStreamChunk):
            self._attempt_hosted = self._attempt_hosted or chunk.commits_output
            display = {"event": chunk.event, **dict(chunk.data)}
            if chunk.event in ("hosted_tool", "citations"):
                self._responses_display.append(display)
                await self.emit(_ev.ProductEvent("provider_activity", {**display, "provider_type": display.get("type"), "type": "provider_activity"}))
            return
        if isinstance(chunk, ResponsesStateFinishChunk):
            self._responses_items = list(chunk.output_items)
        await super().on_chunk(chunk)   # 框架侧 usage / finish_reason 落位（它只认 FinishStreamChunk）
        if isinstance(chunk, FinishStreamChunk):
            self._absorb_finish_chunk(chunk)
            return

        # 正文 / 思考 / 工具分片三型且内容非空才是实质输出：停在 chunk 边界（早于 event
        # accumulator / SSE 下游），保证首个实质内容到达后不会再有迟到的 prefill 脉冲
        # 覆盖真实内容。role-only 空开场帧、空增量与 usage-only 帧不构成有效输出。
        has_substantive_output = (
            (isinstance(chunk, (TextStreamChunk, ReasoningStreamChunk)) and bool(chunk.text))
            or (isinstance(chunk, ToolCallStreamChunk) and bool(chunk.id or chunk.name or chunk.arguments_delta))
        )
        if not has_substantive_output:
            return
        await self._stop_prefill_progress()
        if not self._ts_substantive_marked:                    # 真实 TTFT
            self._ts_substantive_marked = True
            if self.mark_timing:
                self.mark_timing("first_substantive_chunk")

        if isinstance(chunk, TextStreamChunk):
            self._mark_stream_channel(text=True)
            self._absorb_text_chunk(chunk.text)
        elif isinstance(chunk, ReasoningStreamChunk):
            self._mark_stream_channel(text=False)
            self._absorb_reasoning_chunk(chunk.text)
        # ToolCallStreamChunk 到这里就结束：装配在框架累积器里，产品层只需上面那两件事

    def _mark_stream_channel(self, *, text: bool) -> None:
        """首 chunk / 首正文 / 首思考三个打点 + ``timings_stream`` staging。

        四型之前这三个打点共用"本帧是否既有正文又有思考"一个判断；拆四型后一个 chunk
        只属于一条通道，故每通道各持一个幂等标记。唯一残留差异：同一供应商帧同时带
        思考与正文时，``timings_stream`` 只带先到那条通道的键（纯诊断字段）。
        """
        mark = self.mark_timing
        first = not self._ts_first_chunk_marked
        self._ts_first_chunk_marked = True
        if first and mark:
            mark("first_stream_chunk")
        if text and not self._ts_text_chunk_marked:
            self._ts_text_chunk_marked = True
            if mark:
                mark("first_text_chunk")
        if not text and not self._ts_thinking_chunk_marked:
            self._ts_thinking_chunk_marked = True
            if mark:
                mark("first_thinking_chunk")
        if first and self.timing_enabled:
            timings: Dict[str, Any] = self.step_timings or {}
            self.timings_stream = {
                k: timings[k]
                for k in ("completion_kw_built", "llm_call_start", "llm_call_await_start",
                          "first_stream_chunk", "first_thinking_chunk", "first_text_chunk")
                if k in timings
            }

    def _absorb_finish_chunk(self, chunk: FinishStreamChunk) -> None:
        """终止帧：usage / finish_reason —— 它们进不了事件流，故需本 seam。

        ``usage`` 已由适配层统一成 mapping（三处来源：chunk 顶层、dict 形态 chunk、
        少数路由挂在 ``choices[0]`` 上的那份），``prompt_tokens_details`` 等缓存统计
        字段原样保留，故 ``_last_stream_usage_raw`` 的下游口径不变。
        """
        if chunk.usage is not None:
            self._last_stream_usage_raw = chunk.usage
            parsed_usage = parse_usage_mapping(chunk.usage)
            if parsed_usage:
                self._last_step_usage = parsed_usage
        if chunk.reason:
            self._stream_finish_reason = chunk.reason

    def _absorb_text_chunk(self, txt: str) -> None:
        """一段正文增量：流式日志 / 思考收尾时刻 / ``first_text_ms`` staging / TTS 喂流。"""
        logger.info(
            f"[{self.request_id}] [TEXT流式] "
            f"{txt.replace(chr(13), chr(92) + 'r').replace(chr(10), chr(92) + 'n')}"
        )
        if self.reasoning_started_ts is not None and self.reasoning_ended_ts is None:
            self.reasoning_ended_ts = time.monotonic()
        if not self._timing_final_staged:
            self._timing_final_staged = True
            mark = self.mark_timing
            if mark:
                mark("first_text_ms")
            timings: Dict[str, Any] = self.step_timings or {}
            if self.timing_enabled and "first_text_ms" in timings:
                ft: Dict[str, Any] = {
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

    def _absorb_reasoning_chunk(self, txt: str) -> None:
        """一段思考增量：思考起始时刻 + ``first_thinking_ms`` 打点。"""
        if self.reasoning_started_ts is None:
            self.reasoning_started_ts = time.monotonic()
        if not self._ts_first_thinking_ms_marked:
            self._ts_first_thinking_ms_marked = True
            if self.mark_timing:
                self.mark_timing("first_thinking_ms")

    @override
    async def before_tool(self, call: Any) -> ToolGate:
        """per-slot staging（args 解析/malformed 判定）→ FlowDoc 门禁 / malformed 拒执行；
        DENY 槽补帧。"""
        i = int(self.dispatch_committed_count or 0)
        self._stage_tool_slot(i)
        gate = await self._gate_tool(call)
        if gate.action is ToolAction.DENY:
            # 内联 15542-15586 帧序：DENY 槽同样走 ready(改写后)/executing/tool_start/
            # 流开启 set{}，框架 DENY 短路不发这些帧 → 在此补齐
            tcd = self.tool_calls_dict or []
            _td: Dict[str, Any] = tcd[i] if i < len(tcd) else {"function": {}}
            _dt_fn: Dict[str, Any] = _td.get("function") or {}
            _name = _dt_fn.get("name") or ""
            from agent.tools.computer_use_visual_lifecycle import (
                clear_run as clear_computer_use_visual_run,
                is_computer_use_tool,
            )
            _denied_tool_name = _name or getattr(getattr(call, "function", None), "name", "")
            if not is_computer_use_tool(_denied_tool_name):
                await clear_computer_use_visual_run(
                    self.user_id,
                    self.chat_run_id or "",
                    "other_tool",
                    conversation_id=self.conversation_id,
                )
            _args = _dt_fn.get("arguments")
            _args_text = _args if isinstance(_args, str) else json.dumps(_args, ensure_ascii=False)
            await self.emit(_ev.ToolCallReady(i, _name, _args_text))
            await self.emit(_ev.ToolExecuting(i))
            await self.emit(_ev.ProductEvent('tool_start', {
                'type': 'tool_start', 'tool_name': _name,
                'arguments': _args_text, 'index': i,
            }))
            await self.emit(_ev.ToolResultDelta(i, {'set': {}}))
        return gate

    async def _gate_tool(self, call: Any) -> ToolGate:
        """执行前门禁通过既有跳执行通道返回结果。
        - 收尾推荐工具仅供异步推荐请求解析执行，普通循环明确拒绝
        - FlowDoc 写→读矫正（就地改 tool_calls_dict[i]，代执行出预构造 doc_read 结果）
        - 参数非法/截断 → 罐头错误结果让模型改正（防 partial-stream 卡死）
        ``runner.skip_kind`` 告诉循环走哪条日志/展示路径。"""
        if call.function.name == reply_recommendations.TOOL_NAME:
            self.skip_kind = "recommendation_denied"
            return ToolGate.deny({
                "success": False,
                "error": "Safety restriction: this tool is reserved for post-run reply recommendations. "
                         "Continue the conversation without calling it.",
            })

        tool_name = self.tool_name
        i = self.slot_index
        tool_calls_dict = self.tool_calls_dict

        _coerced, _coerced_res = await _flowdoc_coerce_write_to_read_if_gate_blocked(
            tool_name=tool_name,
            parsed_tool_args=self.parsed_tool_args,
            user_id=self.user_id,
            conversation_id=self.conversation_id,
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
        # tool_calls_dict 那份已经在 _stage_tool_slot 改成剥离后的参数，但**执行用的是框架手里
        # 这个 call 对象**（流式装配阶段就造好，prepare_dispatch 之后按对象引用传下来）——
        # 只改 dict 不影响它，模型自带的 __double_check_approved 会原样送到执行端。
        # 就地换掉它的 arguments，让「解析出的参数」与「真正执行的参数」是同一份。
        if self.stripped_internal_args:
            _call_fn = getattr(call, "function", None)
            if _call_fn is not None:
                _call_fn.arguments = json.dumps(self.parsed_tool_args, ensure_ascii=False)
        return ToolGate.proceed()

    async def _block_wait(self, kind: str) -> AsyncIterator[Tuple[Any, Any]]:
        """通用阻塞等待异步生成器：轮询已解出的结果，间歇发保活帧。
        产品经 runner 属性提供 ``<kind>_poll``（async () -> result|None）及可选
        ``<kind>_keepalive`` / ``_timeout`` / ``_timeout_result``（None = 用默认）。"""
        def _a(suffix: str, default: Any) -> Any:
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
        end_reason = "cancelled"
        try:
            while waited < timeout:
                res = (await poll()) if poll is not None else None
                if res is not None:
                    end_reason = "resolved"
                    if isinstance(res, dict):
                        res_d = cast(Dict[str, Any], res)
                        _st = str(res_d.get("status") or "").strip().lower()
                        _rst = str(res_d.get("review_status") or "").strip().lower()
                        if _st in ("timeout", "expired") or _rst in ("timeout", "expired"):
                            end_reason = "expired"
                        elif _st in ("cancelled", "canceled") or _rst in ("cancelled", "canceled"):
                            end_reason = "cancelled"
                    yield None, res
                    return
                if since_keepalive >= keepalive_every:
                    since_keepalive = 0.0
                    yield keepalive, _INTERACT_UNSET
                await asyncio.sleep(interval)
                waited += interval
                since_keepalive += interval
            end_reason = "expired"
            yield None, timeout_result
        finally:
            if kind in ("ask", "safety"):
                _await_kind = "ask_user_question" if kind == "ask" else "sensitive_review"
                _run_id = str(getattr(self, "chat_run_id", "") or "")
                _review_id = str(getattr(self, "safety_review_id", "") or "") if kind == "safety" else ""
                _created_at = str(
                    getattr(self, "aq_created_at" if kind == "ask" else "safety_review_created_at", "") or ""
                )
                _r = redis_clients.redis_client_user
                if end_reason != "resolved" and _r is not None:
                    try:
                        if kind == "ask":
                            delete_pending_interaction_key_if_owned(
                                _r,
                                _get_ask_user_question_key(self.user_id, self.conversation_id),
                                expected_run_id=_run_id,
                                expected_created_at=_created_at,
                            )
                        elif _review_id:
                            delete_pending_interaction_key_if_owned(
                                _r,
                                _get_sensitive_review_key(self.user_id, self.conversation_id, _review_id),
                                expected_run_id=_run_id,
                                expected_created_at=_created_at,
                            )
                    except Exception:
                        logger.debug("_block_wait cleanup pending key failed conv=%s kind=%s", self.conversation_id, kind, exc_info=True)
                _cleared = clear_inflight_awaiting(
                    _r,
                    self.user_id,
                    self.conversation_id,
                    run_id=_run_id or None,
                    kind=_await_kind,
                    review_id=_review_id or None,
                    created_at=_created_at or None,
                )
                if _cleared:
                    notify_awaiting_user(
                        self.user_id,
                        self.conversation_id,
                        False,
                        kind=_await_kind,
                        reason=end_reason,
                    )

    @override
    async def after_execute(self, call: Any, result: Any, index: int) -> Interaction:
        """ask_user_question 完整 staging（PUI/redis/截断/落库）→ 挂起或 block-wait；
        敏感命令二次确认（_safety_prepare）同款。"""
        tool_name = call.function.name
        if tool_name == "ask_user_question" and isinstance(result, dict):
            result = cast(Dict[str, Any], result)
            if result.get("status") == "presented" and isinstance(result.get("questions"), list):
                # 原地等待的提问（handle_tool_call 已把桥接 / 关挂起的 InteractionRequest 换成 presented）：
                # 登记 + 「请回应」帧，然后阻塞轮询答案。
                stage_ask_user_question(self, index, result["questions"])
                for _e in self.aq_events or []:
                    await self.emit(_e)
                return Interaction.wait_for(self._block_wait("ask"))
        # 敏感命令二次确认：产品 staging（tmp 预放行 / 审核 / 挂起 / 退回重想 / 阻塞等待）。
        if isinstance(result, dict):
            result = cast(Dict[str, Any], result)
            if result.get("requires_double_check"):
                handled, result = await self._safety_prepare(call, result, index)
                if not handled:
                    return Interaction.proceed(result)
                _suspend_marker = None
                for _e in self.safety_review_events or []:
                    if isinstance(_e, _ev.Suspended):
                        _suspend_marker = _e.marker
                        continue
                    await self.emit(_e)
                if self.safety_suspend:
                    return Interaction.suspend(_suspend_marker or {
                        'kind': 'sensitive_review', 'tool_name': call.function.name,
                        'index': index, 'done': True,
                    })
                if self.safety_rejected:
                    return Interaction.proceed((self.safety_result if self.safety_result is not None else result))
                if self.safety_poll is not None:
                    return Interaction.wait_for(self._block_wait("safety"))
                return Interaction.proceed((self.safety_result if self.safety_result is not None else result))
        # 批量标题解密授权（list_conversations）：**真挂起**（与 ask/敏感确认统一）。
        # list_conversations handler 已登记 conv_titles_req 记录（含 base 密文行）+ 发 SSE 授权窗，
        # 返回 status=titles_presented；这里截断落库挂起标记、本 run 收尾结束（不占 run 槽、
        # active run 撤下、重启不丢），等用户点 允许/拒绝 → submit_conversation_titles_decision
        # 续起 run，apply_resume 据决策重建列表作为本工具返回注入续跑（approve 明文 / reject 密文）。
        if tool_name in ("list_conversations", "subagent_find_sessions") and isinstance(result, dict):
            result = cast(Dict[str, Any], result)
            if result.get("status") == "titles_presented":
                if not SUSPEND_RESUME_USER_INPUT:
                    return Interaction.proceed(result)   # 关挂起兜底：直接把密文列表回给 agent
                _tcd = self.tool_calls_dict or []
                _tcid = _tcd[index].get("id") if index < len(_tcd) else None
                _hidden_raw = result.get("hidden_ids")
                _hidden = cast(List[Any], _hidden_raw) if isinstance(_hidden_raw, list) else []
                _req_id = str(result.get("titles_request_id") or "").strip()
                marker = {
                    "kind": "titles_authorization",
                    "tool_call_id": _tcid,
                    "tool_name": tool_name,
                    "titles_request_id": _req_id,
                    "run_id": (self.chat_run_id or ""),
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "msg_count_at_suspend": len(self.chat_messages),
                }
                # 授权按钮内嵌进发起工具的卡（list_conversations 或 subagent_find_sessions(scope=all)）：发
                # run-SSE 事件，客户端据 index/tool_call_id 把该 tool block 标成 awaiting_authorization + auth_request。
                await self.emit(_ev.ProductEvent('tool_authorization_required', {
                    'type': 'tool_authorization_required',
                    'authorization_kind': 'titles',
                    'tool_name': tool_name,
                    'index': index,
                    'tool_call_id': _tcid,
                    'request_id': _req_id,
                    'requester_conversation_id': self.conversation_id,
                    'count': len(_hidden),
                    'target_ids': _hidden,
                }, ensure_ascii=False))
                await stage_authorization_suspend(self, index, _tcd, marker)
                return Interaction.suspend(marker)
        # 档 B 对话访问授权（未授权）：**真挂起**（与上同构）。request_conversation_access 与
        # subagent_get_session(flops 读任意对话) 共用这条路径（S-align 期一收敛）——两者返回
        # status=needs_authorization 即在此挂起，marker/emit 的 tool_name 用**实际工具名**，续起 run
        # 据 marker.tool_name 重跑发起它的工具（interrupt_helpers.apply_resume 已按 marker.tool_name 分派）。
        if (
            tool_name in (
                "request_conversation_access", "subagent_get_session",
                "subagent_continue", "subagent_start",
            )
            and isinstance(result, dict)
        ):
            result = cast(Dict[str, Any], result)
            if result.get("status") == "needs_authorization":
                if not SUSPEND_RESUME_USER_INPUT:
                    return Interaction.proceed(result)
                _tcd = self.tool_calls_dict or []
                _tcid = _tcd[index].get("id") if index < len(_tcd) else None
                _areq_id = str(result.get("request_id") or "").strip()
                _target = str(result.get("target_conversation_id") or "")
                # 读授权(access) 与 写授权(send，subagent_continue) 共用挂起/续起机制（凭据=目标 K_conv、
                # 决策端点 /access/decision、resume 据 marker.tool_name 重跑发起工具）；action 仅供前端切文案。
                _auth_action = str(result.get("authorization_action") or "read")
                _pta = self.parsed_tool_args
                marker: Dict[str, Any] = {
                    "kind": "conversation_access",
                    "tool_call_id": _tcid,
                    "tool_name": tool_name,
                    "access_request_id": _areq_id,
                    "target_conversation_id": _target,
                    "parsed_tool_args": (cast(Dict[str, Any], _pta) if isinstance(_pta, dict) else {}),
                    "run_id": (self.chat_run_id or ""),
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "msg_count_at_suspend": len(self.chat_messages),
                }
                # 授权按钮内嵌进发起工具的卡（与 titles / safety 同款 run-SSE 标记）。
                await self.emit(_ev.ProductEvent('tool_authorization_required', {
                    'type': 'tool_authorization_required',
                    'authorization_kind': str(result.get("authorization_kind") or "access"),
                    'authorization_action': _auth_action,
                    'tool_name': tool_name,
                    'index': index,
                    'tool_call_id': _tcid,
                    'request_id': _areq_id,
                    'requester_conversation_id': self.conversation_id,
                    'target_conversation_id': _target,
                    'reason': str(result.get("reason") or ""),
                    # 这次要客户端解/上送哪几把钥：目标 K_conv / 目标 bound agent 的 K_agent。
                    # 纯追加字段，老客户端读不到就按"只要 conv 钥"的历史语义走（服务端同样默认）。
                    'need_conv_key': bool(result.get("need_conv_key", True)),
                    'need_agent_key': bool(result.get("need_agent_key", False)),
                    'target_agent_id': str(result.get("target_agent_id") or ""),
                }, ensure_ascii=False))
                await stage_authorization_suspend(self, index, _tcd, marker)
                return Interaction.suspend(marker)
        return Interaction.proceed()

    @override
    async def build_tool_message(self, call: Any, result: Any) -> Optional[Dict[str, Any]]:
        """产品 tool 消息形态（ensure_ascii=False 的 JSON 序列化）。"""
        await self._check_bound_agent_authorization()
        tcd = self.tool_calls_dict or []
        i = int((self.slot_index or 0))
        tool_call_id = tcd[i].get("id") if i < len(tcd) else getattr(call, "id", None)
        msg = {
            "role": "tool",
            "tool_call_id": tool_call_id,
            "run_id": self.chat_run_id,
            "content": json.dumps(result, ensure_ascii=False),
        }
        # 本槽即将由框架同步 append 并递增 dispatch_committed_count，清空部分流缓冲防跨槽串味
        self._active_tool_index = None
        self.acc_partial = None
        self._tool_started_at = None
        return msg

    @override
    async def on_tool_result(self, call: Any, result: Any, index: int) -> None:
        """tool_call_done + CoWriter/CoPlanner 布局帧 → per-slot 副作用 → 槽位推进。"""
        _ok = not (
            isinstance(result, dict)
            and (
                cast(Dict[str, Any], result).get("error")
                or cast(Dict[str, Any], result).get("success") is False
            )
        )
        await self.emit(_ev.ProductEvent('tool_call_done', {
            'type': 'tool_call_done', 'index': index, 'success': _ok,
        }))
        conversation = self.session.meta or {}
        tool_name = call.function.name
        parsed_tool_args = self.parsed_tool_args
        # 布局 apply 现在自带"读根 key 基线 + 立刻 patch 回根 key"（与 HTTP 端点同一条路径），
        # 带同步 Redis I/O → 下线程，别拿 512KB 级根 meta 的往返钉住事件循环拖全站 SSE。
        _cowriter = await asyncio.to_thread(
            apply_cowriter_layout_after_flowdoc_tool,
            conversation, self.conversation_id, tool_name, parsed_tool_args, result,
            user_id=self.user_id,
        )
        if _cowriter:
            await self.emit(_ev.ProductEvent('cowriter_layout', _cowriter, ensure_ascii=False))
        _coplanner = await asyncio.to_thread(
            apply_coplanner_layout_after_flowtask_tool,
            conversation, self.conversation_id, tool_name, parsed_tool_args, result,
            user_id=self.user_id,
        )
        if _coplanner:
            await self.emit(_ev.ProductEvent('coplanner_layout', _coplanner, ensure_ascii=False))
        # local_terminal_open 的 UI 投影：把 agent 自建的终端挂进 cocoder 桶（同步 Redis I/O，
        # 同样下线程）。发的是**整桶**帧 —— 不改 active_mode、不抢用户当前左栏，见 cocoder_layout 模块头。
        _cocoder = await asyncio.to_thread(
            apply_cocoder_layout_after_terminal_open,
            conversation, self.conversation_id, tool_name, parsed_tool_args, result,
            user_id=self.user_id,
        )
        if _cocoder:
            await self.emit(_ev.ProductEvent('cowriter_layout', _cocoder, ensure_ascii=False))
        # local_terminal_close 的反向同步：把关掉的终端 tab 从 cocoder 桶里摘掉，
        # 别给用户留一个点开就"复活"成空壳 shell 的死 tab。
        _cocoder_closed = await asyncio.to_thread(
            apply_cocoder_layout_after_terminal_close,
            conversation, self.conversation_id, tool_name, parsed_tool_args, result,
            user_id=self.user_id,
        )
        if _cocoder_closed:
            await self.emit(_ev.ProductEvent('cowriter_layout', _cocoder_closed, ensure_ascii=False))
        # 浏览器工具调用后：若本对话的 cobrowser 模态尚未开启，自动打开（整桶帧，保留其它子桶）。
        _cobrowser = await asyncio.to_thread(
            apply_cobrowser_layout_after_browser_tool,
            conversation, self.conversation_id, tool_name, parsed_tool_args, result,
            user_id=self.user_id,
        )
        if _cobrowser:
            await self.emit(_ev.ProductEvent('cowriter_layout', _cobrowser, ensure_ascii=False))
        # ── per-slot 副作用（inline 16034-16133 等价）：device touch / 附件 /
        # vision 收集 / skill 正文注入收集 ──
        if isinstance(result, dict):
            result = cast(Dict[str, Any], result)
            _tool_dev = str(result.get("device_id") or "").strip()
            if _tool_dev:
                _touch_conversation_mentioned_device(self.session.meta, device_id=_tool_dev)
            if redis_clients.redis_client_user is not None:
                _req_dev = _tool_dev or (
                    str(cast(Dict[str, Any], parsed_tool_args).get("device_id") or "").strip()
                    if isinstance(parsed_tool_args, dict)
                    else ""
                )
                _res_bid = str(
                    result.get("binding_id")
                    or (
                        cast(Dict[str, Any], parsed_tool_args).get("binding_id")
                        if isinstance(parsed_tool_args, dict)
                        else ""
                    )
                    or ""
                ).strip()
                if (
                    tool_name in ("local_computer_window_action", "local_computer_window_observe")
                    and result.get("requires_user_choice") is True
                    and _res_bid
                ):
                    _interrupted_disp = bool(
                        result.get("interrupted_dispatched")
                        or result.get("dispatched")
                        or result.get("previous_interrupted_dispatched")
                    )
                    record_cu_collab_pause(
                        redis_clients.redis_client_user,
                        self.user_id,
                        self.conversation_id,
                        device_id=_req_dev,
                        binding_id=_res_bid,
                        run_id=str(self.chat_run_id or ""),
                        interrupted_dispatched=_interrupted_disp,
                        ttl_seconds=SUSPENDED_USER_INPUT_TTL_SECONDS,
                    )
                elif (
                    tool_name == "local_computer_window_observe"
                    and result.get("ok") is True
                    and str(result.get("human_control_state") or "") == "collaborating"
                    and _res_bid
                ):
                    clear_cu_collab_pause(
                        redis_clients.redis_client_user,
                        self.user_id,
                        self.conversation_id,
                        binding_id=_res_bid,
                    )
                elif (
                    tool_name == "local_computer_unbind_window"
                    and result.get("ok") is True
                    and _res_bid
                ):
                    clear_cu_collab_pause(
                        redis_clients.redis_client_user,
                        self.user_id,
                        self.conversation_id,
                        binding_id=_res_bid,
                    )
        if tool_name == "local_file_to_attachment_url" and isinstance(result, dict):
            result = cast(Dict[str, Any], result)
            if result.get("ok") is True or result.get("success") is True:
                _att_url = str(result.get("url") or "").strip()
                if _att_url:
                    _sz = result.get("size_bytes")
                    _att_mime_raw = result.get("mime_type")
                    _att_mime = _att_mime_raw if isinstance(_att_mime_raw, str) else None
                    _att_name = str(result.get("filename") or "attachment")
                    _append_conversation_attachment(
                        self.session.meta, url=_att_url, filename=_att_name, mime_type=_att_mime,
                        size_bytes=int(_sz) if isinstance(_sz, int) else None, source="agent",
                    )
                    # 立刻写根 key（而非只改内存等 run 收尾）：本步之后只要还有下一步，
                    # 下一步顶 _prepare_step 的 _refresh_meta_from_database 会用 Redis 里
                    # 的旧 attachments 覆盖掉刚 append 的这条内存态，见函数 docstring。
                    if redis_clients.redis_client_user is not None:
                        try:
                            append_conversation_attachment_to_root_meta(
                                redis_clients.redis_client_user, self.conv_key,
                                url=_att_url, filename=_att_name, mime_type=_att_mime,
                                size_bytes=int(_sz) if isinstance(_sz, int) else None, source="agent",
                            )
                        except Exception as _att_persist_err:
                            logger.warning(
                                f"[{self.request_id}] {_time_offset(self.request_start_time)} "
                                f"附件立即落根 key 失败（将靠 run 收尾兜底，可能仍被下一步刷新冲掉）: {_att_persist_err}"
                            )
                    _maybe_enqueue_video_preview(
                        user_id=self.user_id, conversation_id=self.conversation_id,
                        url=_att_url, filename=_att_name, mime_type=_att_mime,
                    )
        _vision_items = _extract_agent_vision_attachments_from_tool_result(
            result, tool_name=tool_name
        )
        if _vision_items:
            _seen_vision_urls = {
                str(cast(Dict[str, Any], it).get("url") or "").strip()
                for it in self.pending_agent_vision_attachments
                if isinstance(it, dict)
            }
            for _vi in _vision_items:
                _vurl = str(_vi.get("url") or "").strip()
                if _vurl and _vurl not in _seen_vision_urls:
                    _seen_vision_urls.add(_vurl)
                    self.pending_agent_vision_attachments.append(_vi)
        if (
            tool_name in ("invoke_skill", "invoke_skill_on_executor")
            and isinstance(result, dict)
            and (cast(Dict[str, Any], result).get("ok") is True or cast(Dict[str, Any], result).get("success") is True)
            and redis_clients.redis_client_user
        ):
            try:
                _inj = pop_root_meta_skill_user_injection(redis_clients.redis_client_user, self.conv_key)
                self.session.meta.pop("active_skill_user_injection", None)
                self.session.meta["active_skill_prompt"] = ""
                if _inj:
                    self.pending_skill_user_injections.append(_inj)
            except Exception as _skill_inj_err:
                logger.warning(
                    f"[{self.request_id}] {_time_offset(self.request_start_time)} "
                    f"skill isMeta user 注入失败: {_skill_inj_err}"
                )
        await self._publish_context_usage()

    @override
    async def on_cancelled(self) -> None:
        """取消收尾：直接消费框架权威状态（``in_dispatch`` / ``dispatch_committed_count`` /
        ``stream_acc``），不倒扫历史。内存尾注只追加一次，存储失败向框架传播。
        """
        if getattr(self, "_cancel_persisted", False):
            return
        await self._stop_prefill_progress()
        if not getattr(self, "_cancel_messages_appended", False):
            if self.in_dispatch:
                try:
                    await self.commit_pending_tool_result()
                except PreflightError:
                    # Authorization failed. Do not fall back to buffered tool output.
                    self._active_tool_index = None
                    self.acc_partial = None
            _acc = self.stream_acc
            _acc_has_output = _acc is not None and (_acc.text or _acc.reasoning or _acc.tool_calls())
            if self.in_dispatch or _acc_has_output:
                self._append_cancel_snapshot_messages()
            else:
                self.chat_messages.append({"role": "assistant", "content": CHAT_INTERRUPT_MARK})
                self.stream_acc = None
                self.in_dispatch = False
                self._active_tool_index = None
            self._cancel_messages_appended = True
        await self._persist_after_interrupt()
        self._cancel_persisted = True

    @staticmethod
    def _tool_calls_to_dict(tool_calls: List[Any]) -> List[Dict[str, Any]]:
        """累积的 tool_call 对象 → OpenAI dict 形态（与内联「转换tool_calls为字典格式」1:1）。"""
        out: List[Dict[str, Any]] = []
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

    def _can_auto_read_ref_card(self) -> bool:
        """仅当本步有效工具域已打开 `/tools/on_executor/basic`（具备 local_read_file 域权限）时才允许自动回读 card。"""
        raw: Any = self.tool_domains_current
        return isinstance(raw, list) and "/tools/on_executor/basic" in cast(List[Any], raw)

    @override
    async def build_reply(self) -> Dict[str, Any]:
        """assistant 轮成型：纯文本轮（与 _assistant_with_reasoning 闭包 1:1）或
        工具调用轮（content=text or None + OpenAI dict tool_calls），键序一致。"""
        text, reasoning, tool_calls = self.assistant_text, self.reasoning_text, self.tool_calls
        # 在成型消息与 responses_metadata.pack_history 计算指纹之前统一规范化代码引用：
        # 1) 中间 tool_calls 步严禁自动回读 card（allow_card_read=False），防止绕过工具卡/审核并把文件内容回灌给 LLM；
        # 2) 仅最终无 tool_calls 步且已开 `/tools/on_executor/basic` 才允许经授权回读 card；
        # 3) 模型私自输出的成对正文一律丢弃，原生 Responses 指纹与最终落库正文保持一致。
        if text and (
            "<flops_ref" in text or "[[ref:" in text or "</flops_ref>" in text
        ):
            _allow_card_read = (not bool(tool_calls)) and self._can_auto_read_ref_card()
            _run_obj = getattr(self, "run", None)
            try:
                text = await _expand_ref_markers_in_assistant(
                    text,
                    fallback_device_id=self.active_device_id,
                    user_id=self.user_id,
                    allow_card_read=_allow_card_read,
                    conversation_id=self.conversation_id,
                    run_id=self.chat_run_id,
                    is_cancelled=(lambda: bool(getattr(_run_obj, "stop_requested", False))),
                )
                self.assistant_text = text
                if self._emit_promoted_text:
                    self._emit_promoted_text = text
            except Exception as _ref_exc:
                logger.warning(f"[{self.request_id}] 规范化代码引用标记失败: {_ref_exc}", exc_info=False)
        r = (reasoning or "").strip()
        _rs, _re = self.reasoning_started_ts, self.reasoning_ended_ts
        chat_run_id = (self.chat_run_id or "")
        last_meta = self.last_call_meta

        def _add_reasoning(d: Dict[str, Any]) -> None:
            if r:
                d["reasoning_content"] = reasoning
                if _rs is not None and _re is not None and _re >= _rs:
                    d["reasoning_seconds"] = round(_re - _rs, 2)

        d: Dict[str, Any]
        if tool_calls:
            d = {"role": "assistant", "content": text if text else None}
            _add_reasoning(d)
            d["tool_calls"] = self._tool_calls_to_dict(tool_calls)
            if chat_run_id and d.get("run_id") is None:
                d["run_id"] = chat_run_id
        else:
            d = {"role": "assistant", "content": text or "", "run_id": chat_run_id}
            _add_reasoning(d)
        self._mark_reasoning_kind(d)
        self._attach_background_event_anchor(d)
        if last_meta:
            d.setdefault("metadata", {})["llm"] = last_meta
        if self._responses_items:
            meta = d.setdefault("metadata", {})
            encrypted = bool(self.session.meta.get("encrypted"))
            k_conv = (self.keys or {}).get("k_conv")
            meta["responses_history"] = responses_metadata.pack_history(d, self._responses_items,
                user_id=self.user_id, model=self.model_for_user, encrypted=encrypted, k_conv=k_conv,
                extra_tokens=max(0, estimate_tokens(json.dumps(self._responses_items, ensure_ascii=False))
                    - estimate_tokens(json.dumps({k: d.get(k) for k in ("content", "tool_calls")}, ensure_ascii=False))))
            responses_metadata.store_display(meta, self._responses_display, encrypted=encrypted, k_conv=k_conv)
        # 救回步提升出来的正文在线端没收到过 token：落轮前补一帧完整 content delta
        # （prefill 拼回开头的场景不补 —— 缺的字在最前面，尾部补帧会错序，交给收尾 revision 对齐）
        if self._emit_promoted_text:
            await self.emit(_ev.TextDelta(self._emit_promoted_text))
            self._emit_promoted_text = ""
        return d

    @override
    def absorb_reply_rescue(self) -> None:
        """救回步提升思考为正文时（基类 ``absorb_reply_rescue`` 直接改 ``self.assistant_text``，
        不经过流式通道）：若救回前原始流正文是空的（``self.stream_acc.text`` 为空——它是
        救回步真实收到过的流式 token，不受提升影响），说明这段提升出来的正文用户在线端
        从没见过，补一帧 TextDelta 追上；已经见过的（如 content_prefill 拼接场景）不重复补。
        """
        rescued = self.reply_rescue
        super().absorb_reply_rescue()
        if rescued is not None and rescued.get("applied") and not self.tool_calls:
            _acc = self.stream_acc
            _raw_text = (_acc.text or "") if _acc is not None else ""
            if not _raw_text and (self.assistant_text or ""):
                self._emit_promoted_text = self.assistant_text

    async def _turn_end(self) -> TurnDecision:
        """收束点续跑判定（只在无工具步末进入 —— should_continue 的 had_tools 门禁
        保证）：穿插队列（框架 pending_input 钩子）→ turn-end drain（任务事件）→ AUTO。

        穿插优先于任务事件：它是用户显式的「现在就要」，排在自动化事件之前。
        待发队列不在此消费 —— 它起新一轮（见 pending_input 文档）。"""
        # 1) 穿插队列：本 run 就地消费、续跑回应（arrival=injection，内联进工作块）
        # Inbox entries can be durable references, not messages. Use the async
        # admission path so flushing stays inside Runtime's serialized,
        # cancel-shielded session I/O lane.
        arrived = await self._land_arrivals_async(await self.pending_input())
        if arrived:
            try:
                # run 内落库：框架细粒度 persist，纯尾部追加，同 on_step_end 落库同款原语。
                await self._sync_messages_and_touch()
            except Exception as _e:
                logger.warning(f"[{self.request_id}] consume user_injection save failed: {_e}")
            logger.info(
                f"[{self.request_id}] {_time_offset(self.request_start_time)} "
                f"收束点消费穿插 {len(arrived)} 条 → 续跑同 run（复用 K_conv）"
            )
            # 帧形态与工具步间隔点投递一致（user_injection，内联进工作块），
            # 不是 send_queue_trigger —— 那是新一轮的起手帧。
            for _umsg in arrived:
                if _umsg.get("kind") == "task_event":
                    await self._activate_protected_wait_events([_umsg])
                    await self.emit(task_event_injection_sse(
                        _umsg["task_event"], content=_umsg.get("content"), msg_id=_umsg.get("_msg_id"),
                    ))
                    continue
                if _umsg.get("isMeta"):
                    continue
                try:
                    await self.emit(_ev.ProductEvent('user_injection', {
                        'type': 'user_injection', 'content': _umsg.get('content'),
                        'arrival': 'injection', 'metadata': _umsg.get('metadata'),
                        '_msg_id': _umsg.get('_msg_id'),
                        'client_msg_id': cast(Dict[str, Any], _umsg['metadata']).get('client_msg_id') if isinstance(_umsg.get('metadata'), dict) else None,
                    }, ensure_ascii=False))
                except Exception:
                    pass
            return TurnDecision.keep_going()

        # 2) 后台任务事件
        drained = await self._drain_task_events_at_turn_end()
        if drained:
            await self._activate_protected_wait_events(drained)
            for _te in drained:
                try:
                    _clean_te = (
                        {k: v for k, v in cast(Dict[str, Any], _te).items() if k != "_queue_receipt"}
                        if isinstance(_te, dict)
                        else _te
                    )
                    await self.emit(task_event_injection_sse(_clean_te))
                except Exception:
                    pass
            if any(event.get("wake") is not False for event in drained):
                return TurnDecision.keep_going()

        return TurnDecision.auto()

    @override
    async def on_loop_end(self) -> None:
        """run 收尾：最终落库/usage_runs/标题 agent（_finish_run）→ usage 帧（终帧之前）。"""
        await self._finish_run()
        await self._publish_context_usage(persist=True)
        final_conversation = (self.final_conversation
                              or self.session.meta or {})
        try:
            _us = final_conversation.get("usage_stats")
        except Exception:
            _us = None
        if _us:
            _ur_last: Any = None
            try:
                _ur_list = final_conversation.get("usage_runs")
                if isinstance(_ur_list, list) and _ur_list:
                    _ur_last = cast(List[Any], _ur_list)[-1]
            except Exception:
                _ur_last = None
            await self.emit(_ev.ProductEvent('usage', {
                'type': 'usage', 'usage_stats': _us, 'usage_run': _ur_last,
                'conversation_id': self.conversation_id,
            }))

    # ── 一步的产品步体（框架 Runner.loop() 驱动）──────────────────────────────
    #
    # 框架 loop() 的外层 while（取消 / step++ / should_continue / 收束）
    # 是唯一生产步循环；run_step 只承载**一步**的产品 wire 协议（ready 全前置、
    # 流式 delta、DENY 补帧、逐 chunk 取消时机、时间/布局帧…）—— 这些是 Flops
    # 前端契约，不进通用框架。emit 经 FlopsRunner.emit 序列化为 SSE 字节。
    # 生产固定配置内联：raise_llm_errors 恒 True（LLM 异常上抛给产品层归类）、
    # tools 恒 None（schemas 恒空，请求由钩子 build_request 构造）。

    # ── should_continue：续跑判定（工具步直通；收束点走 _turn_end → TurnDecision）──

    @override
    async def should_continue(self) -> bool:
        # Only identical calls at the current run's history tail count. Recovery
        # reconstructs chat_messages, so no in-memory counter or framework change.
        if self.had_tools:
            if self._direct_subagent_terminal_step:
                self._recommendation_request = None
                self.assistant_text = ""
                self.reasoning_text = ""
                self.last_call_meta = None
                self.llm_call_identity = None
                return False
            repeated = repeated_tail_tool(self.chat_messages, self.chat_run_id)
            if repeated:
                self._recommendation_request = None
                notice = (
                    f"工具 {repeated} 已连续调用 {TOOL_REPEAT_LIMIT} 次无进展，"
                    "已自动暂停，回复可继续"
                )
                # Use the normal final-assistant path in on_loop_end/_finish_run:
                # it appends and persists this text after the last tool result.
                # Never reuse the tool step's reasoning or model-usage metadata.
                self.assistant_text = notice
                self.reasoning_text = ""
                self.last_call_meta = None
                self.llm_call_identity = None
                await self.emit(_ev.TextDelta(notice))
                return False
            # Tool steps do not consume turn-end task events or pending user input.
            return True
        decision = await self._turn_end()
        return decision.should_continue(self.had_tools)

    @override
    def tool_context(self, call: Any, stream_sink: Any = None) -> Any:
        """执行器上下文补产品维度：本步 tool_domains（步顶算好）与 client_ip。"""
        tcid = str(getattr(call, "id", "") or "") or None
        domains = list(self.tool_domains_current or ["/tools"])
        if tcid and tcid.endswith(DIRECT_SUBAGENT_CALL_ID_SUFFIX) and "/tools/subagent" not in domains:
            domains.append("/tools/subagent")
        return ToolContext(
            user_id=self.user_id,
            conversation_id=self.conversation_id,
            function_name=call.function.name,
            tool_domains=domains,
            client_ip=self.client_ip,
            stream_sink=stream_sink,
            registry=self.runtime.registry, session=self.session, runtime=self.runtime,
            run_id=self.chat_run_id or None,
            tool_call_id=tcid,
            resume_of=self.resuming.get(tcid) if tcid else None,
            origin_device_id=self._tool_origin_device_id(),
        )

    def _tool_origin_device_id(self) -> str:
        from infra.device_attribution import sanitize_device_id
        from .message_list import MessageList, _is_on_running_event_loop  # pyright: ignore[reportPrivateUsage]
        input_id = ''
        source = ''
        msgs = self.session.messages
        lo = (
            msgs.window_start
            if (isinstance(msgs, MessageList) and _is_on_running_event_loop())
            else 0
        )
        for index in range(len(msgs) - 1, lo - 1, -1):
            message = msgs[index]
            if message.get('role') == 'user' and not message.get('isMeta'):
                metadata = cast(Dict[str, Any], message.get('metadata') or {})
                input_id = str(message.get('_msg_id') or metadata.get('timestamp') or f'index:{index}')
                source = sanitize_device_id(metadata.get('origin_device_id'))
                break
        previous_input = getattr(self, '_attribution_input', None)
        if previous_input == input_id:
            return str(getattr(self, '_attribution_origin', ''))
        store = getattr(getattr(self, 'runtime', None), 'run_store', None)
        request = self.context
        if previous_input is None and request is not None:
            if request.internal_resume or request.resume_user_interaction:
                marker: Dict[str, Any] = self.session.meta.get(self.session.suspended_field) or {}
                run_id = request.internal_resume_run_id or str(marker.get('run_id') or '')
                reader = getattr(store, 'get_origin_attribution', None)
                saved = reader(run_id, self.user_id, self.conversation_id) if reader else None
                if saved and saved.get('input_id') == input_id:
                    source = sanitize_device_id(saved.get('device_id'))
                elif not saved:
                    source = ''
            elif request.background_trigger:
                from .task_origin import background_origin
                source = background_origin(self.session.messages, self.user_id, self.conversation_id)
            elif request.intent.value == 'continue':
                source = sanitize_device_id(request.origin_device_id)
        self._attribution_input = input_id
        self._attribution_origin = source
        saver = getattr(store, 'save_origin_attribution', None)
        if saver and self.chat_run_id:
            saver(self.chat_run_id, self.user_id, self.conversation_id, source, input_id)
        return source

    @override
    async def execute_tool(self, call: Any, *, stream_sink: Any = None) -> Any:
        """经产品执行器（工具名兼容 / 域解析 / 执行端路由 / 敏感扫描）执行。"""
        await self._check_bound_agent_authorization()
        dispatch_call = call
        tcid = str(getattr(call, "id", "") or "")
        fn = getattr(call, "function", None)
        fn_name = str(getattr(fn, "name", "") or "")
        if tcid.endswith(DIRECT_SUBAGENT_CALL_ID_SUFFIX) and fn_name in ("subagent_start", "subagent_continue"):
            raw_args = getattr(fn, "arguments", "")
            try:
                parsed_args: Any = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            except (ValueError, TypeError):
                parsed_args = None
            if isinstance(parsed_args, dict):
                runtime_args: Dict[str, Any] = dict(cast(Dict[str, Any], parsed_args))
                runtime_args[DIRECT_SUBAGENT_INTERNAL_WAKE_ON_DONE_KEY] = False
                if fn_name == "subagent_start" and "title" not in runtime_args:
                    runtime_args[DIRECT_SUBAGENT_INTERNAL_ALLOW_UNTITLED_KEY] = True
                dispatch_call = SimpleNamespace(
                    id=tcid,
                    type=getattr(call, "type", "function"),
                    function=SimpleNamespace(
                        name=fn_name,
                        arguments=json.dumps(runtime_args, ensure_ascii=False),
                    ),
                )
        try:
            result = await _flops_tool_executor.execute(dispatch_call, self.tool_context(call, stream_sink))
        except Exception:
            if active_agent_run_crypto.get() is not None:
                raise PreflightError("受保护的工具调用未完成。") from None
            raise
        await self._check_bound_agent_authorization()
        return result

    @override
    async def on_interaction_request(self, call: Any, index: int, req: InteractionRequest) -> Any:
        """子 agent 转呈的提问不挂起 —— 子 agent 会话正在执行端等这个答案，改为原地阻塞等
        （关挂起开关时独立提问同样原地等）：换成 presented 结果，after_execute 据此 wait_for。
        此外，若用户已在目标窗口边框提前点击协作决定（early-click），直接返回结果不重复挂起提问。"""
        if req.kind == "ask_user_question" and redis_clients.redis_client_user is not None:
            pause_rec = get_cu_collab_pause(redis_clients.redis_client_user, self.user_id, self.conversation_id)
            cur_run = str(self.chat_run_id or "").strip()
            if (
                isinstance(pause_rec, dict)
                and str(pause_rec.get("status") or "") == "resolved"
                and str(pause_rec.get("source") or "") == "window_overlay"
                and str(pause_rec.get("decision") or "").strip()
                and (not str(pause_rec.get("run_id") or "").strip() or str(pause_rec.get("run_id") or "").strip() == cur_run)
            ):
                qs = list(req.payload.get("questions") or [])
                early_answers = build_cu_collab_overlay_answers(
                    decision=str(pause_rec.get("decision") or ""),
                    binding_id=str(pause_rec.get("binding_id") or ""),
                    interrupted_dispatched=bool(pause_rec.get("interrupted_dispatched")),
                    questions=qs,
                )
                clear_cu_collab_pause(
                    redis_clients.redis_client_user,
                    self.user_id,
                    self.conversation_id,
                    binding_id=str(pause_rec.get("binding_id") or "") or None,
                )
                return {
                    "success": True,
                    "status": "answered",
                    "questions": qs,
                    "answers": early_answers,
                    "resolved_by": "window_overlay",
                    "message": "用户已直接在目标窗口边框上做出协作选择（见 answers）。请据此继续，不要重复提问。",
                }
        if req.kind == "ask_user_question" and (self.bridge_subagent_ctx or not SUSPEND_RESUME_USER_INPUT):
            return {"status": "presented", "questions": list(req.payload.get("questions") or [])}
        return req


__all__ = ["FlopsRunner"]

# 进行中 run 的 K_conv / K_agent 暂存（仅进程内存，run_id -> (kconv, kagent)）。
# 设计：加密对话的密钥运行期一律不进 keystash，只在产品层 SIGTERM 早期 wrapper 里把
# 这张表 flush 进 keystash 供新进程 recovery take。模块内存而非 Run 字段：续起 run
# 在前奏（load+解密）阶段还没有 Run 对象，且 SIGTERM 时 worker task 的 contextvar
# 已不可达。端点在 run_id 确定后登记；run 终态（_teardown_run）/ 续起失败 / 端点
# 早抛时清理。（原 server._inflight_run_keys 迁入。）
inflight_run_keys: Dict[str, Tuple[Optional[bytes], Optional[bytes]]] = {}

# 进程级注入（部署事实，startup 一次）：SSE 序列化器 / 版本号 / active-run 指针清理
# / 会话日志开启器。
_sse_serializer: Any = None       # 旧的生成器形态序列化器（迁移期遗留，已不用；待清）
_event_to_wire: Any = None        # 单事件 → SSE 字符串（GAP-1：产品 wire 序列化，emit 边界用）
_server_version: str = ""
_session_log_opener: Any = None

# 帧录制钩子（None=生产零开销）：golden harness 在 emit 边界设它，抓每条落入 run 的
# 序列化帧。取代旧的 server._sse_serialize tee（序列化搬进 FlopsRunner.emit 后，
# 那个录制点不再是帧必经之路）。
_FRAME_TAP: Any = None
# 主 system prompt 全文采样钩子（golden 字节基准；身份组装迁移用，见
# docs/COMPOSE_REQUEST_DESIGN.md）。非测试环境恒 None，零开销。
_SYSTEM_TAP: Any = None


def set_sse_serializer(fn: Any) -> None:
    global _sse_serializer
    _sse_serializer = fn


def set_event_serializer(fn: Any) -> None:
    """注入单事件 → SSE 字符串的产品序列化器（GAP-1）。emit 在此把框架事件对象翻成
    wire 字节；已是字符串的帧（迁移期未转换的）直接透传。"""
    global _event_to_wire
    _event_to_wire = fn


def set_server_version(v: str) -> None:
    global _server_version
    _server_version = str(v or "")




def set_session_log_opener(fn: Any) -> None:
    global _session_log_opener
    _session_log_opener = fn


# 执行端在途任务喊停（WS 传输是产品层部署事实）：startup 经 setter 注入。
# run.stop() 生效时经 Run.on_stop 触发 —— 检查点轮询只能停在边界，用户机器上
# 正在跑的子进程需要有人当场去 terminate（ARCHITECTURE.md §5 打断：Run.on_stop）。
_executor_inflight_cancel: Any = None


def set_executor_inflight_cancel(fn: Any) -> None:
    global _executor_inflight_cancel
    _executor_inflight_cancel = fn


# 侧栏刷新通知（进程内 SSE 基础设施在产品层）：startup 经 setter 注入。
_sidebar_refresh_notifier: Any = None


def set_sidebar_refresh_notifier(fn: Any) -> None:
    global _sidebar_refresh_notifier
    _sidebar_refresh_notifier = fn


# 智能概括完成后走同一条 per-user inbox SSE；与 sidebar_refresh 不同，它携带
# 窄卡片字段，让在线端直接合并内存元数据、不必重拉整个会话列表。
_conversation_summary_notifier: Any = None


def set_conversation_summary_notifier(fn: Any) -> None:
    global _conversation_summary_notifier
    _conversation_summary_notifier = fn


# 挂起待决策的**用户级**广播。授权类（access / titles）本来就在 server 侧发 inbox 事件，
# 而 safety / ask 只发 run-SSE —— 后台触发的 run 撞上敏感确认或提问时，用户没开那个对话就
# 完全看不到，那一轮一直挂着。这里补一条同通道的用户级提醒，让四类对齐。
_pending_decision_notifier: Any = None


def set_pending_decision_notifier(fn: Any) -> None:
    global _pending_decision_notifier
    _pending_decision_notifier = fn


def notify_pending_decision(runner: "FlopsRunner", kind: str) -> None:
    """告诉在线客户端"这条对话有一个待你决策的挂起"。best-effort，失败不影响挂起本身。"""
    fn = _pending_decision_notifier
    if fn is None:
        return
    try:
        _t = asyncio.create_task(fn(runner.user_id, runner.conversation_id, kind))
        _t.add_done_callback(lambda _f: _f.exception())
    except Exception:
        pass


_awaiting_user_notifier: Any = None


def set_awaiting_user_notifier(fn: Any) -> None:
    global _awaiting_user_notifier
    _awaiting_user_notifier = fn


def notify_awaiting_user(
    user_id: str,
    conversation_id: str,
    awaiting: bool,
    *,
    kind: str = "",
    reason: str = "",
) -> None:
    """推送会话级 waiting-for-user-response 状态变化（inbox SSE）。best-effort。"""
    fn = _awaiting_user_notifier
    if fn is None or not user_id or not conversation_id:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    try:
        _t = loop.create_task(
            fn(user_id, conversation_id, bool(awaiting), kind=kind or None, reason=reason or None)
        )
        _t.add_done_callback(lambda _f: _f.exception() if not _f.cancelled() else None)
    except Exception:
        pass

def _estimate_chat_tools_schema_l1_sizes(
    r: Any,
    user_id: str,
    conversation: Any,
) -> Optional[Tuple[int, int]]:
    """
    与 chat_stream 每步传入 litellm 的 tools 列表同口径：build_available_tools_for_chat 结果
    的 JSON。返回 (字符数, CJK-aware token 估值)。工具中文描述 + JSON 密度都让 latin 粗折
    低估，token 走 estimate_tokens 在真 JSON 上算。多模态首轮省略 tools 时实际请求会更小，
    此处按「带工具」估算偏保守。失败 → None。
    """
    if not r or not user_id or not isinstance(conversation, dict):
        return None
    conversation = cast(Dict[str, Any], conversation)
    try:
        _opened_raw: List[Any] = conversation.get("opened_tool_packages") or []
        if not isinstance(_opened_raw, list):  # pyright: ignore[reportUnnecessaryIsInstance] —— conversation 是 Redis/JSON 落库回读的宽松结构，字段实际形状不受注解保证
            _opened_raw = []
        opened_packages: List[str] = [
            p.strip()
            for p in _opened_raw
            if isinstance(p, str) and p.strip() and p.startswith("/tools/") and p != "/tools"
        ]
        skill_overlay: List[Any] = conversation.get("skill_tool_package_overlay") or []
        if not isinstance(skill_overlay, list):  # pyright: ignore[reportUnnecessaryIsInstance] —— conversation 是 Redis/JSON 落库回读的宽松结构，字段实际形状不受注解保证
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
        tools_json = json.dumps([*available_tools, reply_recommendations.TOOL_SCHEMA], ensure_ascii=False)
        return len(tools_json), estimate_tokens(tools_json)
    except Exception as exc:
        logger.debug("context_projection_l1 tools schema size estimate failed: %s", exc)
        return None


async def execute_manual_compaction(
    *,
    runtime: Any,
    user_id: str,
    conversation_id: str,
    request_id: str,
    keys: Optional[Mapping[str, Any]] = None,
    is_run_active_fn: Optional[Callable[[], Awaitable[bool]]] = None,
    mode: str = "standard",
) -> Optional[Dict[str, Any]]:
    """手动立即压缩编排：复用 Runner 的真实 system/tools 固定开销、互斥槽位与代际 CAS 持久化。

    不创建 Run、不追加消息、不自动开启请求录制；失败或无可压缩内容时原代际与原始消息均不变。
    """
    from . import context_policy
    from .data import hybrid_store
    from flops_agent.engine.stable_compaction import STATE_KEY

    session = await runtime.load_session(
        conversation_id,
        owner_id=user_id,
        keys=keys,
        create_if_missing=False,
    )
    if session is None or not session.meta:
        return None

    conv_key = f"conversation:{user_id}:{conversation_id}"
    session.meta["messages"] = session.messages
    msg_count = len(session.messages)

    def _state_snapshot() -> Tuple[Optional[int], Optional[str], Optional[str], Optional[int]]:
        st_raw = session.meta.get(STATE_KEY)
        st = cast(Dict[str, Any], st_raw) if isinstance(st_raw, dict) else {}
        gen_raw = st.get("generation")
        gen = int(gen_raw) if isinstance(gen_raw, int) and not isinstance(gen_raw, bool) else None
        reason_raw = st.get("reason")
        reason = str(reason_raw) if isinstance(reason_raw, str) and reason_raw else None
        aid_raw = session.meta.get("active_context_summary_id")
        aid = str(aid_raw).strip() if isinstance(aid_raw, str) and aid_raw.strip() else None
        covers: Optional[int] = None
        sums_raw = session.meta.get("context_summaries")
        if aid and isinstance(sums_raw, list):
            for rec in cast(List[Any], sums_raw):
                if isinstance(rec, dict) and cast(Dict[str, Any], rec).get("id") == aid:
                    cee = cast(Dict[str, Any], rec).get("covers_exclusive_end")
                    if isinstance(cee, int) and not isinstance(cee, bool):
                        covers = cee
                    break
        return gen, reason, aid, covers

    if not context_compress_enabled():
        if context_policy.ENABLED:
            try:
                await asyncio.to_thread(context_policy.refresh, user_id, conversation_id, session.meta)
            except Exception:
                pass
        gen, reason, aid, covers = _state_snapshot()
        res = translate_compaction_outcome("disabled", message_count=msg_count)
        res.update(
            detail=res["message"],
            conversation_id=conversation_id,
            generation=gen,
            trigger_reason=reason,
            active_context_summary_id=aid,
            covers_exclusive_end=covers,
        )
        return res

    if msg_count < 2:
        if context_policy.ENABLED:
            try:
                await asyncio.to_thread(context_policy.refresh, user_id, conversation_id, session.meta)
            except Exception:
                pass
        gen, reason, aid, covers = _state_snapshot()
        res = translate_compaction_outcome("skip:not_needed", message_count=msg_count)
        res.update(
            detail=res["message"],
            conversation_id=conversation_id,
            generation=gen,
            trigger_reason=reason,
            active_context_summary_id=aid,
            covers_exclusive_end=covers,
        )
        return res

    runner = FlopsRunner(runtime=runtime, session=session, query=None, run=cast(Any, None))
    runner.user_id = user_id
    runner.conversation_id = conversation_id
    runner.conv_key = conv_key
    runner.request_id = request_id
    runner.chat_messages = session.messages
    runner.keys = keys

    _r = redis_clients.redis_client_user
    bound_agent, _ = resolve_conversation_bound_agent_id(
        _r, user_id, conversation_id, session.meta, redis_key=conv_key,
    )
    runner.bound_agent = bound_agent
    main_model = get_conversation_model(user_id, session.meta) or str(session.meta.get("model") or "")
    _sys_text, _tools_list = await runner.prepare_compaction_overhead(main_model)

    outcome = await run_manual_compaction_exclusive(
        user_id=user_id,
        conversation_id=conversation_id,
        redis_client=_r,
        redis_key=conv_key,
        main_model_id=main_model,
        primary_system_l1_chars=runner.primary_cc,
        tools_schema_l1_chars=runner.tools_cc,
        primary_system_l1_tokens=runner.primary_tok,
        tools_schema_l1_tokens=runner.tools_tok,
        request_id=request_id,
        mode=mode,
    )

    res = translate_compaction_outcome(outcome, message_count=msg_count)
    committed_generation: Optional[int] = None
    if res.get("compacted") is True and outcome.startswith("ok:generation="):
        try:
            committed_generation = int(outcome.split("=", 1)[1])
        except (TypeError, ValueError):
            committed_generation = None

    state_refreshed = True
    try:
        if context_policy.ENABLED:
            await asyncio.to_thread(context_policy.refresh, user_id, conversation_id, session.meta)
        else:
            from .compress import refresh_compaction_state_from_redis
            refresh_compaction_state_from_redis(_r, conv_key, session.meta)
    except Exception as exc:
        state_refreshed = False
        logger.warning(
            "[%s] manual compaction state refresh failed after outcome=%s (%s)",
            request_id,
            "committed" if res.get("compacted") is True else "not_committed",
            type(exc).__name__,
        )

    gen, reason, aid, covers = _state_snapshot()
    if res.get("compacted") is True:
        if gen is None:
            gen = committed_generation
        if reason is None:
            reason = "manual_extreme_compaction" if mode == "extreme_latest_run" else "manual_compaction"
    res.update(
        conversation_id=conversation_id,
        generation=gen,
        trigger_reason=reason,
        active_context_summary_id=aid,
        covers_exclusive_end=covers,
    )
    if not res["ok"]:
        res["detail"] = res["message"]
        return res
    if res.get("compacted") is not True:
        return res

    # The generation is already atomically committed. Everything below is display-only
    # enrichment and must never turn that durable success into an HTTP failure.
    res["display_data_complete"] = False
    if not state_refreshed:
        return res
    summaries_refreshed = True
    try:
        summaries = await asyncio.to_thread(hybrid_store.list_conv_compactions, conversation_id)
        if summaries:
            session.meta["context_summaries"] = summaries
            gen, reason, aid, covers = _state_snapshot()
            res.update(
                generation=gen if gen is not None else committed_generation,
                trigger_reason=reason or "manual_compaction",
                active_context_summary_id=aid,
                covers_exclusive_end=covers,
            )
    except Exception as exc:
        summaries_refreshed = False
        logger.warning(
            "[%s] manual compaction committed but summary display refresh failed (%s)",
            request_id,
            type(exc).__name__,
        )

    # 成功提交新代际后：仅当本对话未在期间新起 run 且历史条数一致时，刷新展示快照（投影 + 上下文环）。
    try:
        from .message_list import MessageList as _MessageList

        display_messages: Any = session.messages
        _db_for_display = getattr(runtime, "database", None)
        if (
            isinstance(session.messages, _MessageList)
            and _db_for_display is not None
            and hasattr(_db_for_display, "open_session_messages")
        ):
            # Re-open a windowed MessageList aligned with the newly committed tail_start
            # so display projection hits O(1) prefix verification instead of O(K^2) per-slot
            # prefix loads against the pre-compaction window.
            display_messages = await asyncio.to_thread(
                functools.partial(
                    _db_for_display.open_session_messages,
                    conversation_id,
                    owner_id=user_id,
                    keys=keys,
                    meta=session.meta,
                ),
            )
        proj_l1: Dict[str, Any] = await asyncio.to_thread(
            build_context_projection_l1_for_api,
            {**session.meta, "messages": display_messages},
            primary_system_l1_chars=runner.primary_cc,
            tools_schema_l1_chars=runner.tools_cc,
            primary_system_l1_tokens=runner.primary_tok,
            tools_schema_l1_tokens=runner.tools_tok,
            model_id=main_model,
        )
        proj_snap = {k: v for k, v in proj_l1.items() if k != "plaintext_available"}
        proj_snap["as_of"] = datetime.now(timezone.utc).isoformat()
        proj_l1["plaintext_available"] = True
        proj_l1["as_of"] = proj_snap["as_of"]

        anchor = context_usage.saved_anchor(session.meta, user_id, conversation_id)
        prev_obs_raw = session.meta.get(context_usage.SNAPSHOT_KEY)
        prev_obs = cast(Dict[str, Any], prev_obs_raw) if isinstance(prev_obs_raw, dict) else {}
        projection_unverified = bool(prev_obs.get("requires_final_wire"))
        wire = await asyncio.to_thread(
            context_usage.project_display_wire,
            session.meta,
            display_messages,
            model_id=main_model,
            system=_sys_text,
            tools=_tools_list,
            primary_tokens=int(runner.primary_tok or 0),
            tools_tokens=int(runner.tools_tok or 0),
            backfill=True,
            pending=False,
            primary_chars=int(runner.primary_cc or 0),
            tools_chars=int(runner.tools_cc or 0),
            projection_model=main_model,
            inject_zwsp=False,
        )
        usage_snap = await asyncio.to_thread(
            context_usage.build_snapshot,
            user_id=user_id,
            conversation_id=conversation_id,
            model_id=main_model,
            run_id="",
            request_id=request_id,
            step=0,
            meta=session.meta,
            messages=display_messages,
            wire=wire,
            tools=_tools_list,
            anchor=anchor,
            streaming=False,
            projection_unverified=projection_unverified,
        )
        usage_snap["requires_final_wire"] = projection_unverified

        concurrent_run = await is_run_active_fn() if is_run_active_fn is not None else False
        db = getattr(runtime, "database", None)
        if not concurrent_run and db is not None:
            stored_count = await asyncio.to_thread(
                functools.partial(db.count_messages, conversation_id, owner_id=user_id),
            )
            if stored_count == len(display_messages):
                session.meta["context_projection_snapshot"] = proj_snap
                session.meta[context_usage.SNAPSHOT_KEY] = usage_snap
                await runtime.patch_session_meta(
                    session,
                    {
                        "active_context_summary_id": aid,
                        "context_projection_snapshot": proj_snap,
                        context_usage.SNAPSHOT_KEY: usage_snap,
                    },
                )

        public_usage = context_usage.context_usage_for_api(
            {**session.meta, "messages": display_messages, "message_count": len(display_messages)},
            user_id=user_id,
            conversation_id=conversation_id,
            selected_model_id=main_model,
            snapshot=usage_snap,
            live=True,
        )
        res.update(
            context_summaries=session.meta.get("context_summaries") or [],
            context_projection_l1=proj_l1,
            context_usage=public_usage,
            display_data_complete=state_refreshed and summaries_refreshed,
        )
    except Exception as exc:
        logger.warning(
            "[%s] manual compaction committed but display snapshot assembly failed (%s)",
            request_id,
            type(exc).__name__,
        )
    return res
