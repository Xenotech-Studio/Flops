"""FlopsRunner —— Flops 产品对 ``flops_agent.Runner`` 的实现。

**位置刻意在产品侧**：内核里出现产品专用 Runner，就等于产品知识又住回内核了。

现状（2026-07-23，内核塌缩完成）：**内核 ``Runner.drive()`` → ``loop()`` 是唯一生产
路径**。``FlopsRunner.loop()`` 只是生命周期外壳（prelude 帧 → pre-loop 装配 →
``super().loop()`` 内核步循环 → 错误归类 → 收尾），步循环本身（取消 /
step++ / suspend / should_continue / LoopFinished）归内核，驱动本类 ``run_step()``
（一步的产品步体）。每个覆写点是内核钩子的**直接实现**（``plan_step`` /
``build_request`` / ``on_chunk`` / ``on_event`` / ``on_stream_end`` / ``build_reply``
/ ``prepare_dispatch`` / ``before_tool`` / ``after_execute`` / ``after_tool`` /
``build_tool_message`` / ``on_step_end`` / ``on_cancelled`` / ``on_loop_end`` /
``finalize`` …）：无 ``_h_*`` 间接层、无 ``ctx`` 事件队列、无 ``drv_*`` 驱动层 ——
钩子直接调私有 helper（``_prepare_step`` / ``_safety_prepare`` / ``_finish_run``
/ ``_persist_cancel_snapshot`` 等）并 ``await self.emit(事件对象)``，
``FlopsRunner.emit`` 收口 wire 序列化。

``_block_wait`` / 模块级 ``stage_*`` / ``_tool_calls_to_dict`` 是内部 helper，
非覆写点。改帧格式 / 分发顺序 / 收尾整形前后，跑
``backend/tests/server_golden_harness.py --check`` 锁字节级 SSE 契约。
"""
from __future__ import annotations

from typing_extensions import override
import asyncio
import functools
import contextvars
import json
import logging
import time
import uuid
from datetime import datetime
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple, Set, cast


from infra import redis_clients
from flops_agent import Interaction, InteractionRequest, Runner, StepPlan
from flops_agent.crypto import keystash as _keystash
from flops_agent.entities.query import Contributor, Query
from flops_agent.entities import events as _ev
from flops_agent.seams.database import sync_session as _kernel_sync_session
from flops_agent.engine.execution import RunStatus
from flops_agent.seams.executor import ToolContext
from flops_agent.engine.interaction import (
    Interaction,
    InteractionKind,
    ToolAction,
    ToolGate,
    TurnDecision,
    UNSET as _INTERACT_UNSET,
)
from agent.llm_system.terminal_normalize import finalize_exec_terminal_result
from agent.tool_system.flowdoc.gate import _flowdoc_coerce_write_to_read_if_gate_blocked  # pyright: ignore[reportPrivateUsage]
from agent.conversation_system.message_normalize import (
    format_message_metadata,
)
from agent.tool_system.sensitive.review import (
    _get_ask_user_question_key,  # pyright: ignore[reportPrivateUsage]
    _get_sensitive_review_key,  # pyright: ignore[reportPrivateUsage]
)
from agent.tool_system.tool_defs import (
    ASK_USER_QUESTION_TTL_SECONDS,
    ASK_USER_QUESTION_WAIT_SECONDS,
    SENSITIVE_REVIEW_TTL_SECONDS,
    SUSPENDED_USER_INPUT_TTL_SECONDS,
    SUSPEND_RESUME_USER_INPUT,
)
from subsystems.push_system.apns import push_event as apns_push_event, spawn_push
from .chatv2_run import get_run_store
from .store import (
    LAYOUT_META_FIELDS,
    pending_send_queue_key,
    pending_task_events_key,
    pop_send_queue_head,
    update_root_meta_active_summary_id,
)
from .task_events import (
    _drain_pending_task_events_into_messages,  # pyright: ignore[reportPrivateUsage]
    drain_task_events_at_chat_entry,
    send_queue_trigger_sse,
    task_event_injection_sse,
)
from agent.usage_system.metering import (
    ConversationUsageTracker,
    build_llm_call_meta,
    extract_context_cache_stats_from_usage,
    parse_usage_from_chunk_or_response,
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
from flops_agent.engine.loop import (
    _STREAM_END,  # pyright: ignore[reportPrivateUsage]
    _result_to_content,  # pyright: ignore[reportPrivateUsage]
    _tc_to_openai,  # pyright: ignore[reportPrivateUsage]
)
from agent.llm_system.auxiliary_model import get_litellm_api_key, get_litellm_model_and_kwargs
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
from agent.llm_system.request_log import write_llm_request_log
from agent.llm_system.thinking_config import (
    default_thinking_strength_for_model,
    silent_reply_rescue_plan_for_model,
    thinking_kwargs_smart,
)
from agent.llm_system.vision_caps import get_model_vision_capabilities
from agent.llm_system.wire_prep import (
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
from agent.conversation_system.json_repair import (
    _json_brackets_balanced,  # pyright: ignore[reportPrivateUsage]
    _try_repair_unquoted_json_values,  # pyright: ignore[reportPrivateUsage]
)
from agent.conversation_system import run_finalize as _run_finalize
from agent.conversation_system.compress import (
    await_context_compaction_if_past_hard_limit,
    build_context_projection_l1_for_api,
    build_llm_messages_with_context_projection,
    estimate_tokens,
    repair_stale_context_summary,
    schedule_async_compaction_if_idle,
)
from agent.conversation_system.run_hooks import RunLifecycleHooks
from agent.conversation_system.interrupt_helpers import (
    resolve_pending_interaction,
)
from agent.conversation_system.run_finalize import prepare_history_revision_sse_after_tool_step_save as _prepare_history_revision_sse_after_tool_step_save
from agent.conversation_system.store import patch_conversation_root_meta, pop_root_meta_skill_user_injection
from agent.conversation_system.task_events import poll_user_injections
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
    format_platform_rules,
    format_runtime_context,
    format_tool_packages,
)
from agent.tool_system.sensitive import decision as _sens_dec
from agent.tool_system.chat_dispatch import (
    _flops_tool_executor,  # pyright: ignore[reportPrivateUsage]
    _merge_tool_result_chunk_delta,  # pyright: ignore[reportPrivateUsage]
    execute_tool,
)
from agent.tool_system.chat_toolset import (
    flops_capabilities,
    project_tools_for_caps,
    _compute_auto_open_tool_packages_prefix_plan,  # pyright: ignore[reportPrivateUsage]
    _merge_silent_on_executor_basic_for_invoke_skill_tool_calls,  # pyright: ignore[reportPrivateUsage]
    _normalize_workspace_skills_list,  # pyright: ignore[reportPrivateUsage]
    build_available_tools_for_chat,
)
from agent.tool_system.executor_memory import _load_executor_memory
from agent.tool_system.executor_routing import _list_online_local_executors
from subsystems.resource_node_system.manager import list_online_resource_nodes as _list_online_resource_nodes
from agent.tool_system.executor_workspace import _get_workspace_root_for_local_tool_session
from agent.conversation_system.message_normalize import (
    _append_conversation_attachment,  # pyright: ignore[reportPrivateUsage]
    _build_agent_vision_inject_user_message,  # pyright: ignore[reportPrivateUsage]
    _expand_ref_markers_in_assistant,  # pyright: ignore[reportPrivateUsage]
    _extract_agent_vision_attachments_from_tool_result,  # pyright: ignore[reportPrivateUsage]
    _maybe_enqueue_video_preview,  # pyright: ignore[reportPrivateUsage]
    _session_default_device_id_for_prompt,  # pyright: ignore[reportPrivateUsage]
    _touch_conversation_mentioned_device,  # pyright: ignore[reportPrivateUsage]
)
from agent.tool_system.registry import (
    get_available_domains,
    get_opened_package_prompts,
    get_tool_catalog_json,
)
from agent.tool_system.sensitive.review import (
    _should_skip_local_exec_sensitive_scan,  # pyright: ignore[reportPrivateUsage]
    wait_sensitive_review_decision,
)
from agent.conversation_system.title_agent import _suggest_conversation_title_sync  # pyright: ignore[reportPrivateUsage]
from agent.tool_system.tool_defs import SENSITIVE_REVIEW_WAIT_SECONDS
from types import SimpleNamespace
from agent.usage_system.aggregation import accumulate_user_usage_for_request
from agent.usage_system.metering import merge_usage_stats

logger = logging.getLogger(__name__)

# 手动打断时补进历史的 assistant 尾注。**唯一定义点**（server.py 的
# _CHAT_INTERRUPT_MARK 引用本常量）：continue_agent 的剥离逻辑按字面匹配它，
# 两处字面量一旦漂移，打断痕迹就剥不掉。
CHAT_INTERRUPT_MARK = "[用户手动打断回复]"

# 批量标题解密授权（list_conversations 挂起式 block-wait）等用户决策的超时秒数；
# 超时 → 返回密文标题列表（不阻断 agent 太久）。带 titles-keepalive 心跳防网关断连。
_TITLES_WAIT_SECONDS = 300.0


def pending_tool_calls_key(run_id: str) -> str:
    """Phase-5.C：run 的未收齐工具派发登记（Redis HASH）。原 server._pending_tool_calls_key。"""
    return f"pending_tool_calls:{run_id}"


# Phase-5.C resume 的请求内传递：本步以旧 run_id 接管派发时，执行端路由据此识别
# "这些 tool_call/task 是续跑不是新发"。原 server 同名 contextvars（server 侧旧名重绑）。
_executor_resume_tool_call_ids: contextvars.ContextVar["frozenset[str]"] = contextvars.ContextVar(
    "_executor_resume_tool_call_ids", default=frozenset()
)
_executor_resume_task_ids: contextvars.ContextVar["frozenset[str]"] = contextvars.ContextVar(
    "_executor_resume_task_ids", default=frozenset()
)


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


def _as_dict_or_none(x: Any) -> Optional[Dict[str, Any]]:
    """独立形参上做 isinstance 收窄，避免污染调用方变量自身的类型（Any 变量原地
    isinstance 收窄会让其类型在该分支后永久带上 dict，级联出一串误报）。"""
    return cast(Dict[str, Any], x) if isinstance(x, dict) else None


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


def stage_authorization_suspend(
    runner: "FlopsRunner", tool_index: int, tool_calls_dict: List[Dict[str, Any]], marker: Dict[str, Any],
) -> None:
    """通用授权挂起落库（批量标题授权 / 档 B 对话访问授权共用；与 ask/safety 的挂起段同构）。

    截断挂起 tool_call 之后未执行的尾部 tool_calls（避免 wire 悬空被误读为「已取消」）、
    写内核挂起标记（``marker`` 自带 kind + 定位信息，run_id 空则由 Runner.drive 终态补写）、
    按 unchanged_prefix_len 快路径落库。调用方随后 ``return Interaction.suspend(marker)`` —— run
    真正收尾结束、active run 撤下（不占槽），决策到达后由续起 run 重入。"""
    suspend_tcid = tool_calls_dict[tool_index]['id'] if tool_index < len(tool_calls_dict) else None
    if not suspend_tcid:
        return
    _susp_prefix = None   # 被裁 assistant 的正向下标：其前消息本轮未动（落库快路径声明）
    for _ri in range(len(runner.chat_messages) - 1, -1, -1):
        _am = runner.chat_messages[_ri]
        if isinstance(_am, dict) and _am.get('role') == 'assistant' and isinstance(_am.get('tool_calls'), list):  # pyright: ignore[reportUnnecessaryIsInstance] —— chat_messages 源自 Redis/JSON 落库回读，元素形状不受静态类型保证
            _cut = None
            for _k, _tc in enumerate(_am['tool_calls']):
                if isinstance(_tc, dict) and str(cast(Dict[str, Any], _tc).get('id') or '') == suspend_tcid:
                    _cut = _k
                    break
            if _cut is not None:
                _am['tool_calls'] = _am['tool_calls'][: _cut + 1]
                # 关键：清掉这条 assistant 上可能残留的旧 tool_calls 密文——否则落库时
                # encrypt_message_for_storage 判「密文 canonical、丢弃明文」，会把我们刚截断的明文
                # tool_calls 丢掉、保留旧密文，导致挂起的 tool_call 落库丢失；续起时该 tool_call 不在
                # messages 里 → apply_resume 认定无可续 → agent 卡死不继续（点允许后一直「提交中」根因）。
                _am.pop('tool_calls_ciphertext', None)
                _susp_prefix = _ri
            break
    runner.runtime.mark_session_suspended(runner.session, marker)
    try:
        conversation = (runner.session.meta or {})
        _conversation_store.merge_meta(conversation, runner.user_id, runner.conversation_id)
        conversation["messages"] = runner.chat_messages
        conversation["updated_at"] = datetime.now().isoformat()
        _conversation_store.save(
            runner.user_id, runner.conversation_id, conversation,
            unchanged_prefix_len=_susp_prefix,
        )
    except Exception as _susp_e:
        logger.warning(f"[{runner.request_id}] suspend(authorization) save failed: {_susp_e}")


def record_ask_user_question(
    runner: "FlopsRunner", questions: List[Any], tool_index: int, ttl_seconds: int,
) -> None:
    """提问登记：aq Redis 记录（客户端 GET 待答 / 自愈判活 / ``/ask/answer`` 幂等与桥接轮询的
    落点）+ APNs 提醒。挂起提问（内核路径）与桥接提问（原地等待）共用。"""
    redis_client_user: Any = redis_clients.redis_client_user
    redis_client_user.set(
        _get_ask_user_question_key(runner.user_id, runner.conversation_id),
        json.dumps({
            "status": "pending",
            "questions": questions,
            "tool_index": tool_index,
            "created_at": datetime.now().isoformat(),
        }),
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
    record_ask_user_question(runner, questions, tool_index, ASK_USER_QUESTION_TTL_SECONDS)


def stage_safety_review(
    runner: "FlopsRunner", tool_index: int, tool_calls_dict: List[Dict[str, Any]], tool_name: str,
    parsed_tool_args: Dict[str, Any], command_text: str, cwd_text: str,
    matched_rules: Optional[List[Any]], local_decision: str, local_reason: str, local_advice: str,
    executor_ctx: Optional[Dict[str, Any]], llm_messages: List[Dict[str, Any]],
) -> None:
    """敏感命令审核 + staging（原 _FlopsAgentHooks._stage_safety_review）。

    写 runner 态：safety_review / safety_review_events / safety_suspend /
    safety_rejected / safety_autoapproved（need_confirm 阻塞等待时另写
    safety_review_id）。"""
    import agent.tool_system.sensitive.review as _sr

    redis_client_user: Any = redis_clients.redis_client_user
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
            _susp_prefix = None
            for _ri in range(len(runner.chat_messages) - 1, -1, -1):
                _am = runner.chat_messages[_ri]
                if isinstance(_am, dict) and _am.get('role') == 'assistant' and isinstance(_am.get('tool_calls'), list):  # pyright: ignore[reportUnnecessaryIsInstance] —— chat_messages 源自 Redis/JSON 落库回读，元素形状不受静态类型保证
                    _cut = None
                    for _k, _tc in enumerate(_am['tool_calls']):
                        if isinstance(_tc, dict) and str(cast(Dict[str, Any], _tc).get('id') or '') == suspend_tcid:
                            _cut = _k
                            break
                    if _cut is not None:
                        _am['tool_calls'] = _am['tool_calls'][: _cut + 1]
                        # 见 stage_authorization_suspend 同处注释：清旧 tool_calls 密文,让落库重新加密截断后的明文。
                        _am.pop('tool_calls_ciphertext', None)
                        _susp_prefix = _ri
                    break

            runner.runtime.mark_session_suspended(runner.session, {
                "kind": "sensitive_review",
                "review_id": review_id,
                "tool_call_id": suspend_tcid,
                "tool_name": tool_name,
                "parsed_tool_args": parsed_tool_args,
                "safety_review": safety_review,
                "run_id": (runner.chat_run_id or ""),
                "created_at": now,
                "msg_count_at_suspend": len([_m for _m in runner.chat_messages if isinstance(_m, dict)]),  # pyright: ignore[reportUnnecessaryIsInstance] —— chat_messages 源自 Redis/JSON 落库回读，元素形状不受静态类型保证
            })
            try:
                conversation = (runner.session.meta or {})
                _conversation_store.merge_meta(conversation, runner.user_id, runner.conversation_id)
                conversation["messages"] = runner.chat_messages
                conversation["updated_at"] = datetime.now().isoformat()
                _conversation_store.save(
                    runner.user_id, runner.conversation_id, conversation,
                    unchanged_prefix_len=_susp_prefix,
                )
            except Exception as _susp_e:
                logger.warning(f"[{runner.request_id}] suspend(sensitive) save failed: {_susp_e}")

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


class PreflightError(RuntimeError):
    """开场门槛不过（没有可用模型 / 供应商 Key 未配）：文案即 str(exc)，经内核 describe_error
    原样上 Error 帧，终态 FAILED。曾是发 Error 帧后 return DONE（loop 外壳消融第 4 步改）。"""


class FlopsRunner(Runner):
    """Flops 的一轮对话执行。**内核 ``Runner.loop()`` 驱动本类的 ``run_step()``** ——
    步循环（取消 / step++ / should_continue / 收束 + 终帧）归内核，
    产品只提供一步的步体（run_step）与内核钩子的直接覆写。emit 经
    ``FlopsRunner.emit`` 序列化为 SSE 字节。
    """


    @override
    def __init__(self, *, runtime: Any, session: Any, query: Any, run: Any):
        super().__init__(runtime=runtime, session=session, query=query, run=run)
        self.scratch: Dict[str, Any] = getattr(runtime, "product_scratch", None) or {}
        self.request_id: str = getattr(runtime, "request_id", "") or ""
        self._init_chat_state()

    def _init_chat_state(self) -> None:
        """一轮 chat 的全部产品状态（原 97 个 scratch 字符串键，Phase B 溶为实例属性）。

        scratch 字符串键已**全部溶解**（最后三键 ``acc_partial`` /
        ``_tool_started_at`` / ``tool_domains_current`` 随 ``_execute_tool_slot``
        收编而入 self）；``self.scratch`` 与 ``_HookContext.scratch`` 仅为
        测试装载器兼容保留，运行期空置。"""
        # ── 请求级依赖（工厂 attach 时注入）───────────────────────────────
        self.chat_run_id = ""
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
        self._usage_ctx_token: Any = None        # on_loop_start 装、_reset_step_contexts 撤
        self._error_message = ""                  # describe_error 记下的用户文案，finalize 失败推送用
        self._llm_proxy_ctx: Any = None
        self.msgs_before_context_cache: Any = None
        # 本步 system 平台尾的三个输入：_prepare_step 每步刷新，build_system_prompt 现场拼平台尾
        self._pkg_catalog: List[Dict[str, str]] = []
        self._opened_prompts: str = ""
        self._runtime_ctx: Dict[str, Any] = {}
        self.user_id = ""
        self.conversation_id = ""
        self.conv_key = ""
        self.chat_messages: List[Dict[str, Any]] = []      # 基类 messages 是 session 属性视图，故用别名
        self.llm_messages: List[Dict[str, Any]] = []
        self.client_ip = ""
        self.active_device_id: Any = None
        self.regenerate = False
        self.continue_agent = False
        self.background_trigger = False
        self.send_queue_trigger = False
        self._send_queue_trigger_consumed = False
        self.inject_zwsp_user_for_llm = False
        self.resume_user_interaction: Any = None
        self.request_body: Dict[str, Any] = {}
        self.flops_auth = ""
        self.primary_cc = 0
        #: run 开始时预建的 system（(已开包, 技能 overlay, 文本)）：量完尺寸给压缩规划，首步复用；事实变了就重建。
        self._prebuilt_system_prompt: Optional[Tuple[Tuple[str, ...], Tuple[str, ...], str]] = None
        self.tools_cc = 0
        self.main_model_for_compress = ""
        self.usage_stats_at_request_start: Any = None
        self.primary_tok: Any = None
        self.tools_tok: Any = None
        self.stream_initial_title: Any = None
        self._session_log: Any = None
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
        self._online_executors: List[Dict[str, Any]] = []      # _step_tool_facts 刷新，available_capabilities 用
        self._online_resource_nodes: List[Dict[str, Any]] = []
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
        self.aq_events: List[Any] = []
        self.ask_poll: Any = None
        self.ask_timeout_result: Any = None
        self.safety_review: Any = None
        self.safety_review_events: List[Any] = []
        self.safety_review_id: Any = None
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
        self.auto_ask_pending_questions: Any = None
        self.auto_continue_subagent: Any = None
        # ── 收尾 ─────────────────────────────────────────────────────────
        self.final_conversation: Any = None
        self.final_messages: Any = None

    # ── 内核 drive() 直接驱动本类 ────────────────────────────────────────────
    #
    # drive() = accept_query（no-op）→ on_loop_start（默认）→ loop（外壳，内含
    # 内核 Runner.loop() 步循环驱动 run_step）→ finalize → run.finish。

    @override
    async def accept_query(self) -> None:
        """no-op：贡献已由 conversation_system.contribution 在端点侧落位并持久化
        （含附件 isMeta / 首条标题 / 设备绑定的产品语义）。基类会把 query.content
        再追加一遍，绝不能走；贡献落位迁入 Runner 后恢复基类语义。"""
        return None

    @override
    async def finalize(self, status: RunStatus) -> None:
        """内核 drive() 在 loop() 之后调本方法：记忆经内核 seam
        ``Agent.schedule_remember``（后台、失败不影响本轮）。

        只在整轮**正常收束**（status=DONE 且 on_loop_end 已落 final_*）时蒸馏 ——
        挂起 / 取消 / plan.stop 的半截轮 final_* 为空或状态非 DONE，不进
        长期记忆。落库不走内核默认 persist：产品各保存点已细粒度落库。
        本轮收场也在此（loop 外壳消融第 3 步，原外壳 finally 前半段）：会话日志关闭、用量/代理
        上下文撤销、TTS 收尾（放在内核 run.finish 之前，确保即便 finish 抛也已通知合成器）、
        完成推送（只在 super().loop() 正常返回时推，含挂起 —— 与历史一致）。
        finish 之后的释放（密钥登记）在 on_run_end。"""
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
        if self.final_conversation is None or self.final_messages is None:
            return
        agent = self.agent
        if agent is None:
            return
        # last_run_id 是产品子类 FlopsSession（conversation_system/flops_session.py）的字段，
        # 内核基类 Session 类型上不可见。
        cast(Any, self.session).last_run_id = self.chat_run_id or ""
        agent.schedule_remember(self.session)

    @override
    async def emit(self, event: Any) -> None:
        """序列化边界（GAP-1）：内核事件对象 → SSE 字符串（``_event_to_wire``），已是
        字符串的帧透传；再落入内核 ``run.emit`` → coalescer → 订阅者。

        产品的 wire 形态收在这一处 —— 循环里 emit 事件对象即可，不必各处自己拼
        ``data: {...}\\n\\n``。harness 经 ``_FRAME_TAP`` 在此抓帧。

        终帧 ``LoopFinished`` 的 send_queue_pending（待发队列长度）在此填 —— 它是
        产品字段，循环只管发对象。每帧后让出事件循环，订阅端逐帧取走不攒批。"""
        if isinstance(event, _ev.LoopFinished) and event.send_queue_pending is None:
            try:
                _r = redis_clients.redis_client_user
                event.send_queue_pending = (
                    int(_r.llen(pending_send_queue_key(self.user_id, self.conversation_id)) or 0)
                    if _r else 0
                )
            except Exception:
                event.send_queue_pending = 0
        s = event if isinstance(event, str) else _event_to_wire(event)
        tap = _FRAME_TAP
        if tap is not None:
            tap(s)
        await super().emit(s)
        await asyncio.sleep(0)

    def _derive_wire_tail_placeholder(self) -> bool:
        """续写口径（continue / reload 续跑）且会话**以未完的助手回复收尾**（内核
        ``Session.ends_with_open_reply``，伴随元消息不参与判定）→ 对 LLM 的 wire
        末尾补一条 ZWSP 合成 user（只进 wire 不落库）。排除 assistant.tool_calls
        在内核判据里：那是等工具结果的中间态，再注 ZWSP 会被夹进 tool 段尾巴，
        DeepSeek 会字面读成「用户发空消息」。"""
        internal_resume = bool(
            str((self.request_body or {}).get("internal_resume_run_id") or "").strip()
        )
        if not (self.continue_agent or internal_resume):
            return False
        return self.session is not None and self.session.ends_with_open_reply  # pyright: ignore[reportUnnecessaryComparison] —— 内核基类 self.session 构造后恒非 None，保留防御式判断不做控制流精简

    async def _assemble_run_context(self) -> None:
        """pre-loop 装配（原 server.generate_response 开场段）：标题/ZWSP 事实定格 →
        bound_agent 解析 → 上下文压缩（尺寸估算 / repair / 软硬上限排空）→ 入口
        drain → LLM 投影消息。结果全部落 ``self.*``，本方法不发帧。"""
        request_id = self.request_id
        request_start_time = self.request_start_time
        conversation = self.session.meta

        # 「贡献」不是 API 概念：改名帧与续写口径的 wire 占位由本轮事实自推导 ——
        # 前者取内核 Session 的 renamed 事实，后者看请求形态 + 历史尾部。
        # 必须在入口 drain（会往尾部追加 task_event isMeta user）之前定格。
        self.stream_initial_title = (
            self.session.take_renamed() if self.session is not None else None  # pyright: ignore[reportUnnecessaryComparison] —— 内核基类 self.session 构造后恒非 None，保留防御式判断不做控制流精简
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
        main_model_for_compress = get_conversation_model(self.user_id, conversation)
        self.main_model_for_compress = main_model_for_compress
        # system 只建一次：run 开始按本步事实预建，量出尺寸给下面的压缩规划用，首步
        # _prepare_step 直接复用（以前这里为量尺寸另拼一整套、含若干 Redis 读）。
        _op, _sk, _eff, _online, _ = self._step_tool_facts()
        _sys_text = await self._build_system_prompt_content(_op, _sk, _eff, _online)
        self._prebuilt_system_prompt = (tuple(_op), tuple(_sk), _sys_text)
        # to_thread：tools schema 估长含若干 Redis 读；repair 纯 CPU。均不卡事件循环。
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
            schedule_async_compaction_if_idle=schedule_async_compaction_if_idle,
            await_context_compaction_if_past_hard_limit=await_context_compaction_if_past_hard_limit,
            key=self.conv_key,
            primary_cc=self.primary_cc,
            tools_cc=self.tools_cc,
            main_model_for_compress=main_model_for_compress,
            meta=conversation,
        )
        self.run_hooks = hooks
        await hooks.await_compaction_pre_loop()
        await hooks.schedule_compaction_pre_loop()
        self.chat_messages = conversation.get("messages", self.chat_messages)

        # send_queue_trigger 自起 run：入场即弹待发队首作为本轮触发消息（无活跃 run
        # 时入队的搁浅消息由此消费 —— 「等一轮工作结束再发」的"没在工作就立刻发"半边）。
        if self.send_queue_trigger:
            _sq_msgs = self._pop_send_queue_head_as_trigger()
            for _sq in _sq_msgs:
                self.chat_messages.append(_sq)
                self._send_queue_trigger_consumed = True
            if _sq_msgs:
                try:
                    _conversation_store.merge_meta(conversation, self.user_id, self.conversation_id)
                    conversation["messages"] = self.chat_messages
                    conversation["updated_at"] = datetime.now().isoformat()
                    _conversation_store.save(self.user_id, self.conversation_id, conversation)
                except Exception as _sq_e:
                    logger.warning(f"[{request_id}] send_queue_trigger 入场消费落库失败: {_sq_e}")
                for _sq in _sq_msgs:
                    try:
                        await self.emit(send_queue_trigger_sse(_sq))
                    except Exception:
                        pass
                logger.info(f"[{request_id}] {_time_offset(request_start_time)} send_queue_trigger 入场消费 1 条待发消息")

        # Drain 后台任务完成事件 → isMeta user 消息（conversation_system/task_events）
        drain_task_events_at_chat_entry(
            user_id=self.user_id, conversation_id=self.conversation_id,
            messages=self.chat_messages, meta=conversation, store=_conversation_store,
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

    def _assistant_with_reasoning(self, content: str) -> Dict[str, Any]:
        # run_id 边界：标记这条 assistant 属于哪个 run（= chat_run_id = 前端 active_chat_v2_run_id）。
        # 前端据此在恢复时只 truncate「当前 active run 的未完成输出」、保留其它 run 的已落库内容
        # （如挂起轮的 assistant），解决续起后刷新/接流时本轮挂起前消息丢失的问题。
        #
        # 每步元信息（reasoning / 耗时 / last_call_meta）从 self 实例属性读。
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

    @override
    async def notify_history_changed(self) -> None:
        """内核「历史变了」通知的产品 wire 实现：下发 history_revision 帧。

        产品粒度与内核默认不同（策略差异非缺口）：只有「流式中不可见」的持久化
        修订才广播（prepare 消费 `_history_revision` 标记并递增持久 seq，随会话
        落库），帧在落库成功后发。无待发修订时 no-op —— 内核基类每步递增的
        run 内 revision 不适用产品 wire（前端契约要的是跨 run 的持久 seq）。"""
        hr = getattr(self, "_pending_history_revision", None)
        self._pending_history_revision = None
        if hr:
            await self.emit(_ev.ProductEvent('history_revision', hr, ensure_ascii=False))

    @override
    async def pending_input(self) -> List[Dict[str, Any]]:
        """内核收束点钩子（deliver="turn"）：**穿插队列**。

        穿插条目原本只在工具步的间隔点投递（``pending_step_input``），而那条路被
        ``run_step`` 的 ``if self.tool_calls:`` 与 ``on_step_end`` 的 ``had_tools``
        双重门禁挡着。于是「agent 正在吐最后一段纯文本时点立刻穿插」的条目本 run
        无人消费，静默留到下一轮才冒出来。收束点补上同一次 poll —— 内核注释早就
        指明了这个位置：「在那里投递才会续跑」。

        复用当前 run 还活着的 K_conv（contextvar）解密，不结束 run、不重新提供密钥。
        历史此刻已完整（收尾正文轮由 run_step 落过）——原样返回，由 _turn_end
        _append_turn 双写进 chat/llm 两列表。**绝不补造 assistant 轮**（历史上
        这里的前身在工具步末补空 assistant，落库成永久「损坏消息」）。

        待发队列**不在此消费**：它的语义是「等这一轮工作结束再发」，起的是新一轮
        （新 run、arrival=trigger、独立轮次），由撤标后的复查 spawn —— 见
        ``server._on_session_run_cleared``。
        """
        return await self.pending_step_input()

    def _pop_send_queue_head_as_trigger(self) -> List[Dict[str, Any]]:
        """弹待发队首 → arrival=trigger 用户消息（一次一条；K_conv 解密）。
        pending_input（收束点续跑）与 send_queue_trigger 入场消费共用。"""
        if not redis_clients.redis_client_user:
            return []
        try:
            if int(redis_clients.redis_client_user.llen(pending_send_queue_key(self.user_id, self.conversation_id)) or 0) <= 0:
                return []
        except Exception:
            return []
        item = pop_send_queue_head(redis_clients.redis_client_user, self.user_id, self.conversation_id)
        if not item:
            return []
        _msg: Dict[str, Any] = item
        try:
            from flops_agent.crypto.crypto_context import get_active_kconv as _gk
            _kconv = _gk()
        except Exception:
            _kconv = None
        if _kconv is not None and "content_ciphertext" in item:
            try:
                from flops_agent.crypto.message_crypto import decrypt_message_for_use as _dec
                _msg = _dec(item, _kconv)
            except Exception:
                _msg = item
        _umsg: Dict[str, Any] = {"role": "user", "content": _msg.get("content"), "arrival": "trigger"}
        if isinstance(_msg.get("metadata"), dict):
            _umsg["metadata"] = _msg["metadata"]
        return [_umsg]

    @override
    async def pending_step_input(self) -> List[Dict[str, Any]]:
        """内核间隔点钩子（deliver="step"，「最近的 loop 间隔点插入」）：穿插队列。

        「立刻穿插」端点把待发条移进穿插队列；本步工具跑完、下次调模型之前全量
        drain（Redis + K_conv 解密），arrival=injection。落历史与 SSE 帧序由
        on_step_end 负责（产品 wire 契约：帧在落库之后发）。
        """
        try:
            return poll_user_injections(self.user_id, self.conversation_id)
        except Exception:
            return []

    async def _prepare_step(self) -> None:
        """步顶产品态刷新（inline 14225-14293 + 14493-14556 等价）。"""
        self.model_for_user = get_conversation_model(self.user_id, self.session.meta)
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
        self._reset_stream_state()
        self._dispatch_slot = 0
        self._in_dispatch = False
        # resume ContextVar 每步复位（inline 14341-14342）
        _executor_resume_tool_call_ids.set(frozenset())
        _executor_resume_task_ids.set(frozenset())
        # 会话级字段刷新 + 可用工具（inline 14254-14293）
        try:
            _conversation_store.merge_meta(self.session.meta, self.user_id, self.conversation_id)
        except Exception as e:
            logger.warning(f"[{self.request_id}] {_time_offset(self.request_start_time)} 重新加载对话状态失败: {e}")
        _op, _sk, _eff, _online, _online_rn = self._step_tool_facts()
        self.available_tools = self.visible_tools()   # 内核可见推导 + 产品能力标签（见 available_capabilities）
        self._opened_packages = _op
        self._skill_overlay = _sk
        # 步顶 tool_domains：挂起重入（before_step 内）要用；每个 slot 再各自刷新
        self.tool_domains_current = ["/tools"] + list(_eff)
        # system：run 开始已按同样事实预建过一份（_assemble_run_context 量尺寸用），首步直接复用；
        # 事实（已开包 / 技能 overlay）变了或已用过则重建。
        _pre = self._prebuilt_system_prompt
        self._prebuilt_system_prompt = None
        if _pre is not None and _pre[0] == tuple(_op) and _pre[1] == tuple(_sk):
            _sys_content = _pre[2]
        else:
            _sys_content = await self._build_system_prompt_content(_op, _sk, _eff, _online)
        if _SYSTEM_TAP is not None:
            _SYSTEM_TAP(_sys_content)
        self.msgs_before_context_cache = (
            [{"role": "system", "content": _sys_content}]
            + build_llm_messages_with_read_pages_display_stripped(self.llm_messages)
        )

    def _step_tool_facts(self) -> Tuple[List[str], List[str], List[str], List[Dict[str, Any]], List[Dict[str, Any]]]:
        """本步工具事实：(已开包, 技能 overlay, 有效工具域, 在线执行端, 在线资源节点)。
        _prepare_step 与 run 开始的预建共用，保证两处看的是同一组事实。"""
        _op = list(self.session.opened_packages)      # 内核维护的会话状态（开关包工具改它并落盘）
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
        # 身份组装走内核形状：Runner 从 Agent **读**文本，再由可覆写的 build_system_prompt
        # 组织成 system。人设 = FlopsAgent.persona（SOUL 按绑定 agent 动态读）；记忆 =
        # Memory seam（reference_text 是产品去重参照，内核签名无此槽，故直调 seam）；
        # 平台各段（规则/工具包/技能/运行时上下文…）的输入每步变，挂到 self 供 build_system_prompt 取用。
        # 字节与 prompts.build_chat_system_prompt_content 逐字相同（golden system 锁）。
        from .flops_memory import FlopsAgent, FlopsMemory   # 延迟：flops_memory 反向 import 本模块
        _agent = self.agent
        if not isinstance(_agent, FlopsAgent):             # 兜底（生产装配恒挂 FlopsAgent）
            _agent = FlopsAgent(memory=FlopsMemory())
        _agent_soul = await _agent.persona(self.session, query=self.query, agent_id=_baid)
        _mem = _agent.memory
        if isinstance(_mem, FlopsMemory):
            _mem_sec = await _mem.recall(
                self.session, query=self.query, agent_id=_baid, reference_text=_mem_ref,
            )
        else:
            _mem_sec = get_agent_memory_system_section_text(
                redis_clients.redis_client_user, self.user_id, _baid, extra_reference_text=_mem_ref,
            )
        _sys_content = self.build_system_prompt(_agent_soul, _mem_sec)
        self.primary_cc = len(_sys_content)
        self.primary_tok = estimate_tokens(_sys_content)
        return _sys_content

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
        """内核可见推导之上只做一件产品事：按执行端能力裁 local_exec_command 的 conda / WSL 字段。"""
        return project_tools_for_caps(super().visible_tools(), getattr(self, "_online_executors", []) or [])

    @override
    def build_system_prompt(self, agent_soul: str, agent_memory: str) -> str:
        """Flops 的 system 组织（内核 Runner.build_system_prompt 覆写）—— 各段平铺。

        连接约定与内核默认一致：每段 strip、空段跳过、段间空一行。2026-09-07 规范化前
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
        system_prompt.append(format_platform_rules(self._pkg_catalog, glossary=self._runtime_ctx.get("glossary")))

        # 工具包目录：有哪些包、哪些已打开。
        system_prompt.append(format_tool_packages(self._pkg_catalog, self._runtime_ctx.get("opened_tool_packages")))

        # 执行端技能：各在线执行端的 workspace_skills。没有在线执行端时为空串、整段不出现。
        system_prompt.append(format_executor_skills(self._runtime_ctx.get("online_executors")))

        # 运行时上下文：日期、设备、开着的包、技能 overlay 等只读事实，固定标题起头。
        system_prompt.append(RUNTIME_CONTEXT_HEADING + format_runtime_context(self._runtime_ctx, opened_package_prompts=self._opened_prompts))

        # 激活技能（旧版兼容）：老会话 Redis 里残留的 active_skill_prompt；新逻辑走对话内元用户消息。
        system_prompt.append(format_active_skill(self._runtime_ctx.get("active_skill_prompt")))

        # 回复风格：谈吐要求，固定收尾。
        system_prompt.append(REPLY_STYLE_SECTION)

        return "\n\n".join(part.strip() for part in system_prompt if part.strip())

    @override
    async def prepare_dispatch(self, tool_calls: List[Any]) -> List[Any]:
        """dispatch 改写 + pre-dispatch save（内核 prepare_dispatch 覆写；inline
        15266-15390 等价）：静默开包 / invoke_skill 前后插，写回 assistant 轮 +
        pending_tool_calls hash。"""
        self._dispatch_slot = 0
        self._in_dispatch = True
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
                    _conversation_store.merge_meta(self.session.meta, self.user_id, self.conversation_id)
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
            # pre-dispatch save + pending_tool_calls hash（inline 15358-15390）
            if tcd and self.chat_run_id and redis_clients.redis_client_user:
                try:
                    _conversation_store.merge_meta(self.session.meta, self.user_id, self.conversation_id)
                    self.session.meta["messages"] = self.chat_messages
                    self.session.meta["updated_at"] = datetime.now().isoformat()
                    await asyncio.to_thread(
                        _conversation_store.save, self.user_id, self.conversation_id, self.session.meta
                    )
                    _pending_key = pending_tool_calls_key(self.chat_run_id)
                    _now_iso = datetime.now().isoformat()
                    _pending_map: Dict[str, str] = {}
                    for _td in tcd:
                        _tid = str((_td.get("id") or "")).strip()
                        if not _tid:
                            continue
                        _fn: Dict[str, Any] = _td.get("function") or {}
                        _pending_map[_tid] = json.dumps({
                            "tool_name": _fn.get("name") or "",
                            "device_id": self.active_device_id or "",
                            "dispatched_at": _now_iso,
                        }, ensure_ascii=False)
                    if _pending_map:
                        redis_clients.redis_client_user.hset(_pending_key, mapping=_pending_map)
                        redis_clients.redis_client_user.expire(_pending_key, 1800)
                except Exception as _e:
                    logger.warning(
                        f"[{self.request_id}] {_time_offset(self.request_start_time)} "
                        f"pre-dispatch save / pending_tool_calls write failed: {_e}"
                    )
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

    def _stage_tool_slot(self, i: int) -> None:
        """per-slot staging（inline 15438-15528 等价）。"""
        try:
            _conversation_store.merge_meta(self.session.meta, self.user_id, self.conversation_id)
        except Exception:
            pass
        self.tool_domains_current = ["/tools"] + list(self.session.effective_packages)
        tcd = self.tool_calls_dict or []
        _td: Dict[str, Any] = tcd[i] if i < len(tcd) else {"function": {}}
        _slot_fn: Dict[str, Any] = _td.get("function") or {}
        tool_name = _slot_fn.get("name") or ""
        tool_args = _slot_fn.get("arguments")
        tool_args_text = tool_args if isinstance(tool_args, str) else json.dumps(tool_args, ensure_ascii=False)
        parsed_tool_args: Dict[str, Any] = {}
        _malformed = False
        _fail_kind = ""
        _parse_err = ""
        if isinstance(tool_args, dict):
            parsed_tool_args = dict(cast(Dict[str, Any], tool_args))
        elif isinstance(tool_args, str):
            _ta = tool_args.strip()
            if _ta:
                try:
                    _obj = json.loads(_ta)
                    if isinstance(_obj, dict):
                        parsed_tool_args = cast(Dict[str, Any], _obj)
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

    @override
    async def on_step_end(self) -> None:
        """tool 步收尾（内核 on_step_end 覆写；inline 16136-16263 等价）：注入
        isMeta user、边界 drain、逐步保存 + history_revision 帧、pending_tool_calls
        清理、"思考中"帧、run 进度清零。纯文本步（无工具）不进。"""
        if not self.had_tools:
            return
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
        # 内核间隔点投递（deliver="step"）：穿插队列经 pending_step_input 钩子
        # poll，原样双写 —— 历史此刻以 tool 结果收尾，append user 即合法，不补轮次。
        _drained_inj = await self.pending_step_input()
        for _inj in _drained_inj:
            self._append_turn(_inj)
        _hr: Optional[Dict[str, Any]] = None
        _save_ok = False
        try:
            _conversation_store.merge_meta(self.session.meta, self.user_id, self.conversation_id)
            self.session.meta["messages"] = self.chat_messages
            self.session.meta["updated_at"] = datetime.now().isoformat()
            _hr = _prepare_history_revision_sse_after_tool_step_save(self.conversation_id, self.session.meta)
            # 下线程：追加快路径本身 O(新增)，但加密写 + 大根 meta（512KB 级）往返仍是
            # 几十 ms 的同步块，工具步高频发生，别钉事件循环拖全站 SSE。
            await asyncio.to_thread(
                _conversation_store.save, self.user_id, self.conversation_id, self.session.meta
            )
            _save_ok = True
            if self.chat_run_id and redis_clients.redis_client_user:
                try:
                    redis_clients.redis_client_user.delete(pending_tool_calls_key(self.chat_run_id))
                except Exception:
                    pass
        except Exception as e:
            logger.error(f"[{self.request_id}] {_time_offset(self.request_start_time)} 保存步骤到 Redis 失败: {e}")
            try:
                _rec: Dict[str, Any] = _conversation_store.load(self.user_id, self.conversation_id) or {}
                _rec["messages"] = self.chat_messages
                _rec["updated_at"] = datetime.now().isoformat()
                if "history_revision_seq" in self.session.meta:
                    _rec["history_revision_seq"] = self.session.meta["history_revision_seq"]
                for _fk in ("cowriter_layout_seq", "cowriter_layout"):
                    if _fk in self.session.meta:
                        _rec[_fk] = self.session.meta[_fk]
                _conversation_store.save(self.user_id, self.conversation_id, _rec)
                self.session.meta.update(_rec)
                _save_ok = True
            except Exception:
                pass
        for _te in _drained_te:
            await self.emit(task_event_injection_sse(_te))
        for _inj in _drained_inj:
            await self.emit(_ev.ProductEvent('user_injection', {
                'type': 'user_injection', 'content': _inj.get('content'),
                'arrival': 'injection', 'metadata': _inj.get('metadata'),
            }, ensure_ascii=False))
        if _save_ok and _hr:
            self._pending_history_revision = _hr
            await self.notify_history_changed()
        # step_complete 之前补一帧"思考中"（inline 16269：刷新后仍见思考态）
        await self.emit(_ev.ReasoningDelta(phase="start"))
        # 真实进展 → 清零 resume_count，避免长会话被自动 resume 上限误杀（inline 17454）
        _run_store = get_run_store()
        if self.chat_run_id and _run_store is not None:
            try:
                _run_store.note_progress(self.chat_run_id)
            except Exception:
                pass

    async def _finish_run(self) -> None:
        """run 收尾（inline 16335-16554 等价，steward 由 finalize 钩子接）。"""
        assistant_message = self.assistant_message or ""
        reasoning_message_content = self.reasoning_message_content or ""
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
            for _k, _v in _meta_now.items():
                if _k not in ("messages", "context_summaries"):
                    self.session.meta[_k] = _v
        except Exception as e:
            logger.warning(f"[{self.request_id}] {_time_offset(self.request_start_time)} 收尾 meta 对齐失败，使用内存中的 meta: {e}")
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
        # 收尾持久化切内核细粒度 persist（胖 save 调用面退役首步，台账 2026-07-24）：
        # - messages：内核 sync_session 三形态（追加/截断/等长换尾）只写差异 ——
        #   「收尾只动末条」不再靠 unchanged_prefix_len 提示参数（§3.3 要它从协议消失）；
        # - meta：patch_meta 手术合并写。两个前置已盘清：① patch 无删除语义 ——
        #   收尾流程不依赖 meta 字段删除传播（运行态标记走内核 None 约定、mirror 字段
        #   root 本就是权威、_history_revision 从不落盘）；② 拆两步的崩溃窗口 ——
        #   与 run 内各保存点同级，可接受。均下线程（redis-py 线程安全，K_conv
        #   contextvar 随 to_thread 复制传播）。
        # 排除存储自维护字段：message_count / leaf_msg_id 由粒度原语随写维护，
        # 用内存陈旧值 patch 会回退它们。
        await asyncio.to_thread(
            functools.partial(_kernel_sync_session, self.runtime.database, self.session, keys=self.keys)  # pyright: ignore[reportArgumentType] —— runtime.database 生产环境恒配置，Optional 仅为内核测试用最简参考态
        )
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
        await asyncio.to_thread(
            functools.partial(
                self.runtime.database.patch_meta,  # pyright: ignore[reportOptionalMemberAccess] —— runtime.database 生产环境恒配置，Optional 仅为内核测试用最简参考态
                self.conversation_id, _meta_fields, owner_id=self.user_id,
            )
        )
        logger.info(
            f"[{self.request_id}] {_time_offset(self.request_start_time)} "
            f"收尾落库完成（{(time.time() - _t_finish_save) * 1000:.0f}ms，{len(final_messages)} 条）"
        )
        # 标题 agent（后台）：触发条件见 run_finalize.should_run_title_agent
        if _run_finalize.should_run_title_agent(final_conversation, final_messages):
            _messages_for_title = _run_finalize.build_title_agent_input(final_messages)
            _cur_title = (final_conversation.get("title") or "").strip() or "新对话"

            async def _k_title_bg(_msgs: List[Dict[str, Any]], _cur: str) -> None:
                try:
                    _nu, _nt, _tu = await asyncio.to_thread(
                        _suggest_conversation_title_sync, _cur, _msgs,
                        self.request_id, self.request_start_time, self.model_for_user or self.model_for_user,
                    )
                    if _nu and _nt:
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
                    logger.warning(f"[{self.request_id}] 标题 agent 后台执行失败: {_te2}", exc_info=False)

            asyncio.create_task(_k_title_bg(_messages_for_title, _cur_title))
        # usage_runs（inline 16503-16554）
        try:
            _snap = self.usage_session.to_dict()
            _run_entry: Dict[str, Any] = {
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

    def _persist_cancel_snapshot(self) -> None:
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
            _partial: Optional[Dict[str, Any]] = None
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
                self.llm_messages.append(_tm)
            self.chat_messages.append({"role": "assistant", "content": CHAT_INTERRUPT_MARK})
            self.llm_messages.append({"role": "assistant", "content": CHAT_INTERRUPT_MARK})
            self.run_hooks.persist_after_interrupt(self.session.meta, self.chat_messages)
            return
        _atc = self._accumulated_tool_calls or []
        _tcd_snap: List[Dict[str, Any]] = []
        for _d in _atc:
            _fn: Dict[str, Any] = _d.get("function") or {}
            _name: str = (_fn.get("name") or "").strip()
            _args: str = (_fn.get("arguments") or "").strip()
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
            self.run_hooks.persist_after_interrupt(self.session.meta, self.chat_messages)
        else:
            _body = ((assistant_message + "\n\n" + CHAT_INTERRUPT_MARK)
                     if assistant_message else CHAT_INTERRUPT_MARK)
            _m_cancel = self._assistant_with_reasoning(_body)
            self.chat_messages.append(_m_cancel)
            self.llm_messages.append(_m_cancel)
            self.run_hooks.persist_after_interrupt(self.session.meta, self.chat_messages)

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
        stage_safety_review(
            self, i, tcd, tool_name, parsed, command_text, cwd_text,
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

    def _rebuild_wire_snapshot_after_resume(self) -> None:
        """resume 注入后重建本步 wire 快照。

        msgs_before_context_cache 在 _prepare_step 里已按**注入前**的 self.llm_messages
        快照过（含系统/记忆重活）；apply_resume 随后才把 answered/审核结果注入
        self.llm_messages。若不重算，本步 build_request → _build_completion_kw 仍用旧快照
        发请求 → 挂起的 ask_user_question/敏感确认 tool_call 在 wire 里悬空 →
        balance_tool_calls_for_wire 补占位，模型误读为「已取消」（conv 2ab78437 事故：
        resume run 首步 wire 带 filler，下一步才对）。
        复用已算好的 system 段（不重跑记忆/系统提示），只用更新后的 llm_messages 换 tool 历史尾部——
        与 _prepare_step 的 msgs_before_context_cache 构造逐字一致。"""
        prev = self.msgs_before_context_cache
        _prev0 = cast(Any, prev[0]) if isinstance(prev, list) and prev else None
        sys_head: List[Dict[str, Any]] = (
            [cast(Dict[str, Any], _prev0)]
            if isinstance(_prev0, dict) and cast(Dict[str, Any], _prev0).get("role") == "system"
            else []
        )
        self.msgs_before_context_cache = (
            sys_head
            + build_llm_messages_with_read_pages_display_stripped(self.llm_messages)
        )

    # ── 请求装配 ─────────────────────────────────────────────────────────────

    def _bind_request_facts(self) -> None:
        """自绑本轮请求级事实 —— 端点不再向 Runner 递任何装配参数（attach 消亡）。

        身份自内核实体（session / run），请求事实自 ``self.context``（即 ChatRequest，
        经 ``runtime.start(context=req)`` 透传），其余当场衍生。"""
        req = self.context
        self.request_id = req.request_id
        self.request_start_time = req.received_at
        self.user_id = self.session.owner_id
        self.conversation_id = self.session.session_id
        self.chat_run_id = self.run.id if self.run is not None else ""  # pyright: ignore[reportUnnecessaryComparison] —— 内核基类 self.run 构造后恒非 None，保留防御式判断不做控制流精简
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
        self.thinking_strength_request = req.thinking_strength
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
        """内核 drive() 在 run.finish() 之后调：finish 之后的释放 = _teardown_run（密钥登记 /
        keystash 暂存）。硬取消也会到这里（内核在上抛 CancelledError 前调）；finish 自身再被取消
        （SIGTERM）则不调 —— 密钥登记留给 recovery。"""
        await self._teardown_run()

    async def _teardown_run(self) -> None:
        """历史 _v2_worker finally 的后半段（run.finish() 之后）：清 active run 指针
        + 内存密钥登记 + keystash 暂存。SIGTERM cancel 路径下 finish 内的 await 再抛
        CancelledError → 本方法不执行 —— 密钥登记留给 recovery，设计如此，勿对
        BaseException 强行兜底。"""
        rid = self.chat_run_id
        # active 指针撤下已归内核（Runner.drive 终态守卫清除 + on_session_run_cleared
        # 产品钩子做 unread/inbox 广播）；teardown 不再自清。
        inflight_run_keys.pop(rid, None)
        keys = self.keys or {}
        if keys.get("k_conv") is not None or keys.get("k_agent") is not None:
            try:
                if keys.get("k_conv") is not None:
                    _keystash.evict(f"kconv:{rid}")
                if keys.get("k_agent") is not None:
                    _keystash.evict(f"kagent:{rid}")
            except Exception:
                pass


    # ── 内核钩子的产品覆写（内核 run_step / loop 直接驱动，无 _h_* 间接层）──────

    @override
    async def plan_step(self) -> StepPlan:
        """step top：产品步态刷新 → 挂起重入 → 桥接/Phase-5.C resume。"""
        await self._prepare_step()
        # 挂起/恢复重入（内联 15411 同源）：必须在 Phase-5.C 检测之前——
        # 挂起轮尾部那条 assistant.tool_calls + 残留 pending_tool_calls 会被
        # Phase-5.C 误判成"派发未收齐"，从而重发 ask_user_question 再问一遍。
        if self.step == 0 and self.send_queue_trigger and not self._send_queue_trigger_consumed:
            # 队列已被别的路径抢先消费（如同刻起的正常 run 在收束点弹走）：本 run 无事可做，
            # 直接收束 —— 绝不能空着往下走，否则模型对着旧历史重答一遍。
            return StepPlan.finish("send_queue_empty")
        if self.step == 0 and self.query is not None and self.query.by is Contributor.ANSWER:
            # 续起：内核把回应（经 resolve_interaction）注入成挂起工具的结果、清标记、落库、发
            # InteractionResolved；没有可应用的待答交互（决策未定 / 标记已清 / 已应答）则收束本 run，
            # 不调模型 —— 否则挂起轮尾部悬空的 tool_call 会被 wire 兜底补成占位、模型误判「已取消」。
            if not await self.apply_answer():
                return StepPlan.finish("resume_user_interaction")
            # 注入进的是 chat_messages；llm_messages 投影与 _prepare_step 拍的 wire 快照都还是注入前的，
            # 必须重算（conv 2ab78437 事故：续起 run 首步 wire 带占位）。
            self.llm_messages[:] = build_llm_messages_with_context_projection(
                self.chat_messages,
                self.session.meta,
                format_metadata=format_message_metadata,
                primary_system_l1_chars=self.primary_cc,
                tools_schema_l1_chars=self.tools_cc,
                model_id=self.main_model_for_compress,
            )
            self._rebuild_wire_snapshot_after_resume()
        return await self._plan_step_bridges()

    # ── 人在回路（内核交互协议的产品侧）────────────────────────────────────

    @override
    def interaction_marker(self, call: Any, index: int, req: InteractionRequest) -> Dict[str, Any]:
        """挂起标记多记两样：``questions`` 顶层复制（客户端 GET 待答问题的回落读它）、
        ``msg_count_at_suspend``（挂起后有新消息即视同放弃的自愈基线）。"""
        marker = super().interaction_marker(call, index, req)
        if req.kind == "ask_user_question":
            marker["questions"] = list(req.payload.get("questions") or [])
        marker["msg_count_at_suspend"] = len([m for m in self.chat_messages if isinstance(m, dict)])  # pyright: ignore[reportUnnecessaryIsInstance] —— chat_messages 源自 Redis/JSON 落库回读，元素形状不受静态类型保证
        return marker

    @override
    async def on_interaction_requested(self, req: InteractionRequest, call: Any, index: int) -> None:
        """挂起前的产品旁路：选择题登记 aq Redis 记录（长 TTL，允许事后很久才回应）+ APNs 提醒。"""
        if req.kind == "ask_user_question":
            record_ask_user_question(
                self, list(req.payload.get("questions") or []), index, SUSPENDED_USER_INPUT_TTL_SECONDS,
            )

    @override
    async def resolve_interaction(self, pending: Dict[str, Any], query: Query) -> Any:
        """回应 → 挂起那次调用的工具结果，按 kind 分派（选择题 / 敏感确认 / 批量标题授权 /
        对话访问授权），决策未定返回 None。逻辑在 interrupt_helpers.resolve_pending_interaction。"""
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
        """静默救回通道按模型选（内核钩子覆写）：DeepSeek 直连走 chat prefix
        completion（实测通过），其余供应商尾部 system 提示兜底。

        DeepSeek 的 prefix 与 function call 全方位互斥（wire 历史含 tool_calls/
        tool 轮即 400），所以先自查本对话 wire 历史——有工具痕迹直接回落 system。"""
        _msgs = self.llm_messages or self.chat_messages or []
        _has_fc = any(
            isinstance(_m, dict) and (_m.get("role") == "tool" or _m.get("tool_calls"))  # pyright: ignore[reportUnnecessaryIsInstance] —— 消息列表源自 Redis/JSON 落库回读，元素形状不受静态类型保证
            for _m in _msgs
        )
        return silent_reply_rescue_plan_for_model(
            self.model_for_user, has_function_calls=_has_fc
        )

    @staticmethod
    def _recent_assistant_has_reasoning(messages: List[Dict[str, Any]]) -> bool:
        """近 12 条里有带 reasoning 的 assistant 轮（合成轮据此补一段思考，与历史一致）。"""
        return any(
            isinstance(_m, dict)  # pyright: ignore[reportUnnecessaryIsInstance] —— 消息列表源自 Redis/JSON 落库回读，元素形状不受静态类型保证
            and _m.get("role") == "assistant"
            and (_m.get("reasoning_content") or "").strip()
            for _m in messages[-12:]
        )

    async def _plan_step_bridges(self) -> StepPlan:
        """步顶桥接注入 → SKIP_LLM，否则 PROCEED（原基类 before_step 体）。

        1. Phase-5.C resume —— step 0 且尾条 assistant.tool_calls 悬空 + Redis
           pending_tool_calls 存在 → 直接派发既有调用（设 resume contextvars），跳过 LLM。
        2. ask_user_question 桥接 —— staged 的子 agent 提问 → 注入合成 ask_user_question。
        3. subagent_continue 桥接 —— staged 的用户答案 → 注入合成 subagent_continue。
        """
        step = self.step
        request_id = self.request_id
        request_start_time = (self.request_start_time or 0.0)
        chat_run_id = (self.chat_run_id or "")
        messages = self.chat_messages
        llm_messages = self.llm_messages
        self.resume_dispatch_only_this_step = False
        redis_client = redis_clients.redis_client_user

        # 1) Phase-5.C resume
        if step == 0 and chat_run_id and redis_client and messages:
            _last_msg = messages[-1] if isinstance(messages[-1], dict) else None  # pyright: ignore[reportUnnecessaryIsInstance] —— chat_messages 源自 Redis/JSON 落库回读，元素形状不受静态类型保证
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
                            str((cast(Dict[str, Any], tc).get('id') if isinstance(tc, dict) else None) or '')
                            for tc in tool_calls_dict
                        }
                        _resume_tool_call_ids.discard('')
                        _resume_task_ids: Set[str] = set()
                        try:
                            _hash_raw: Dict[Any, Any] = redis_client.hgetall(pending_key) or {}
                            for _k_b, _v_b in _hash_raw.items():
                                _v_s = _v_b.decode("utf-8") if isinstance(_v_b, bytes) else str(_v_b)
                                try:
                                    _entry = json.loads(_v_s)
                                except Exception:
                                    continue
                                if isinstance(_entry, dict):
                                    _entry = cast(Dict[str, Any], _entry)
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
                        return StepPlan.dispatch(tool_calls_dict)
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
            llm_messages.append(_cont_asst)
            self.assistant_msg = _cont_asst
            self.tool_message_content = ""
            self.resume_dispatch_only_this_step = True
            logger.info(
                f"[{request_id}] {_time_offset(request_start_time)} "
                f"自动续接 subagent（无叙述）→ 注入 subagent_continue 把用户选择喂回 session "
                f"{str(_cont_args['session_id'])[:8]}，跳过 LLM 直接 dispatch"
            )
            return StepPlan.dispatch([_cont_tc])

        return StepPlan.call_llm()

    @override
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


    async def _build_completion_kw(self) -> Dict[str, Any]:
        """本步 LLM completion kwargs（原基类 build_request 体）：dashscope 显式
        cache → wire 整形 → 非视觉剥图 → tool_calls 补齐归位 →
        请求落盘 → litellm model/kwargs + smart thinking → 组装。
        输入取 scratch；旁路输出（call_messages / request_params）写回 scratch。"""
        model_for_user = self.model_for_user
        available_tools: List[Any] = self.available_tools or []
        step = self.step
        request_id = self.request_id
        conversation_id = self.conversation_id
        user_id = self.user_id
        request_start_time = (self.request_start_time or 0.0)

        msgs_before_context_cache = self.msgs_before_context_cache
        _cm_after_dash = maybe_apply_dashscope_context_cache(
            msgs_before_context_cache, model_for_user
        )
        dashscope_explicit_cache_attempted = _cm_after_dash is not msgs_before_context_cache
        call_messages = wire_assistant_messages_for_model(model_for_user, _cm_after_dash)
        call_messages = strip_image_url_parts_for_nonvision_model(call_messages, model_for_user)
        call_messages = materialize_image_urls_as_base64_for_model(call_messages, model_for_user)
        # 本地严格模板模型（flops/ Ollama，如 qwen3.8 模板硬 raise 非首 system）：保留首条 system、
        # 其余 system 转 user（比 gateway 归并更彻底——转后除首条无任何 system）。云模型零拷贝跳过。
        call_messages = convert_nonfirst_system_to_user_for_local_models(call_messages, model_for_user)
        call_messages = balance_tool_calls_for_wire(call_messages)
        # 静默救回注入（内核 apply_reply_rescue，wire-only）：放在全部 wire 整形
        # 之后，注入的 prefill/system 引导不被整形误伤；请求落盘日志因此也包含
        # 引导原文。除 messages 外的键是请求级覆盖（如 DeepSeek prefix completion
        # 切 beta 端点的 api_base），组装 completion_kw 后最后并入。
        _rescue_wire = self.apply_reply_rescue({"messages": call_messages})
        call_messages = _rescue_wire.pop("messages")
        _rescue_overrides = _rescue_wire

        # 静默救回 prefill 步不带 tools（DeepSeek prefix 与 function call 互斥；
        # 救回步的唯一目的是把正文说出来，也确实不需要工具）。
        _rescue_drop_tools = bool(self.reply_rescue and self.reply_rescue.get("drop_tools"))
        _tools_for_request: List[Any] = [] if _rescue_drop_tools else available_tools

        # LLM 请求原文落盘：**逐对话开关**（会话 meta.llm_request_log 为 True 才写），不受站点级
        # 开关控制。此处的 messages 对加密对话已是明文，站点级全量落盘等于把明文写上磁盘
        # （2026-09-07 发现并清理 33GB）。开关暂存会话 meta，后续移入加密内容内以防改写 Redis 绕过。
        if self.session.meta.get("llm_request_log") is True:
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
            "tools_count": len(available_tools) if available_tools else 0,
        }
        self.call_messages = call_messages
        self.request_params = _request_params
        return _completion_kw

    @override
    async def on_stream_end(self) -> None:
        """流结束：本步 usage 记账 + assistant 消息的 metadata.llm。"""
        if self.reasoning_started_ts is not None and self.reasoning_ended_ts is None:
            self.reasoning_ended_ts = time.monotonic()
        usage = self._last_step_usage
        model = self.model_for_user or ""
        tracker = self.usage_session
        if tracker is not None:
            tracker.add_step(model, usage)
        mark = self.mark_timing
        timings: Dict[str, Any] = self.step_timings or {}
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
            step=self.step + 1,
            duration_s=time.time() - (self._step_started_at or time.time()),
            request_params=self.request_params,
            time_to_first_token_ms=(self.compute_ttft_ms or (lambda: 0))(),
            thinking_time_ms=(self.compute_thinking_ms or (lambda: None))(),
            text_generation_ms=(self.compute_text_generation_ms or (lambda: 0))(),
        )

    @override
    async def after_tool(self, call: Any, result: Any) -> Any:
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
            result = cast(Dict[str, Any], result)
            _raw_stream_stdout = cast(Dict[str, Any], acc_partial).get("stdout") if isinstance(acc_partial, dict) else None
            result = finalize_exec_terminal_result(
                result, raw_stream_stdout=_raw_stream_stdout
            )
            if tool_name in ("subagent_start", "subagent_continue") and isinstance(result, dict):
                result = cast(Dict[str, Any], result)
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
        """内核 drive() 在 loop() 之前调：**本轮开场**（loop 外壳消融第 2 步，原外壳开场段
        原样迁此）—— 请求事实绑定 → TTS 合成器 → prelude 帧 → pre-loop 装配
        （``_assemble_run_context``：标题/ZWSP 事实、bound_agent、system 预建与尺寸、压缩、
        入口 drain、llm_messages）→ 模型 / 用量追踪 / 代理环境（跨越整个循环，挂 self，
        ``_reset_step_contexts`` 幂等撤掉）。这里抛异常不经 loop 外壳：内核 ``drive`` 记
        FAILED、经 ``describe_error`` 发 Error。"""
        self._bind_request_facts()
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
        # ── pre-loop 装配：标题/ZWSP 事实、bound_agent、压缩、入口 drain、llm_messages ──
        await self._assemble_run_context()
        conversation = self.session.meta

        model_for_user = get_conversation_model(self.user_id, conversation)
        self.model_for_user = model_for_user
        usage_session = ConversationUsageTracker(MODEL_PRICE_REFERENCE)
        self.usage_session = usage_session
        self._usage_ctx_token = set_conversation_usage_tracker(usage_session)
        # 主对话与管理端能力测试共用 agent.llm_system.proxy_config.llm_proxy_env_for_model：
        # OpenRouter 等走代理避区域锁；MiniMax / DashScope / DeepSeek / BoundlessAI 直连。
        self._llm_proxy_ctx = llm_proxy_env_for_model(model_for_user)
        self._llm_proxy_ctx.__enter__()
        logger.info(f"[{request_id}] {_time_offset(request_start_time)} ========== 开始生成响应 ==========")
        logger.info(f"[{request_id}] {_time_offset(request_start_time)} 使用模型: {model_for_user}")

        # ── 门槛（loop 外壳消融第 4 步：曾是发 Error 帧后 return DONE，现抛 PreflightError →
        #    内核 drive 记 FAILED、经 describe_error 原文发 Error 帧；store 里如实记 failed）──
        # 无可用模型：用户没在 allowlist 页配置任何供应商 key，也不在官方套餐订阅组
        if not model_for_user or not str(model_for_user).strip():
            logger.error(f"[{request_id}] {_time_offset(request_start_time)} 无可用模型（用户未配 key 且非订阅）")
            raise PreflightError("当前没有可用模型。请到「设置 → 模型」为某个供应商配置你自己的 API Key，或联系管理员加入股东订阅。")
        # 检查当前模型对应供应商的 API Key 是否已设置（BYOK：用户自配；官方套餐：后台订阅 key）
        _api_key = get_litellm_api_key(model_for_user)
        if not _api_key or not str(_api_key).strip():
            logger.error(f"[{request_id}] {_time_offset(request_start_time)} API Key 未设置（模型: {model_for_user}）")
            raise PreflightError("当前模型所需 API Key 未配置。若是你自己的供应商，请到「设置 → 模型」填入该供应商的 API Key；若是股东订阅，请联系管理员。")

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
            # 随本 run 末尾保存一并落 Redis 根 meta + SQLite。每次发消息都刷新一次。
            try:
                _proj_snap = {k: v for k, v in _proj_l1.items() if k != "plaintext_available"}
                _proj_snap["as_of"] = datetime.now().isoformat()
                conversation["context_projection_snapshot"] = _proj_snap
            except Exception:
                pass
            await self.emit(_ev.ProductEvent('context_projection_l1', {'type': 'context_projection_l1', 'conversation_id': self.conversation_id, 'context_projection_l1': _proj_l1}, ensure_ascii=False))
        except Exception as _proj_emit_err:
            logger.debug(
                f"[{request_id}] context_projection_l1 SSE emit failed: {_proj_emit_err}"
            )

        # 工具调用循环（见 README How the system works）— 内核 Runner.loop() 驱动 run_step
        logger.info(f"[{request_id}] {_time_offset(request_start_time)} 开始工具调用循环")
        if self.run is not None and _executor_inflight_cancel is not None:  # pyright: ignore[reportUnnecessaryComparison] —— 内核基类 self.run 构造后恒非 None，保留防御式判断不做控制流精简
            # 打断传播到在途工具执行：stop 生效即对执行端下发 cancel_tool。
            _uid, _cid = self.user_id, self.conversation_id
            self.run.on_stop(lambda: _executor_inflight_cancel(_uid, _cid))

    @override
    def describe_error(self, exc: BaseException) -> str:
        """内核 drive() 在 finalize 之前调：把本轮失败翻成用户可读文案（Error 帧的 message）。
        门槛失败（PreflightError）原文即文案；其余经 llm_system.error_reporting 归类（额度 /
        模型不存在 / 上下文超长……），诊断字段与堆栈只进日志。文案记在 self._error_message
        供 finalize 的失败推送用。"""
        _pfx = f"[{self.request_id}] {_time_offset(self.request_start_time)} "
        if isinstance(exc, PreflightError):
            self._error_message = str(exc)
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
        return event

    @override
    async def on_tool_executing(self, call: Any, index: int) -> None:
        """产品 tool_start 帧 + 流打开 ToolResultDelta（紧随 ToolExecuting 之后）。"""
        tool_name = call.function.name
        tool_args_text = self.tool_args_text
        if tool_args_text is None:
            _ta = getattr(call.function, "arguments", "")
            tool_args_text = _ta if isinstance(_ta, str) else json.dumps(_ta, ensure_ascii=False)
        await self.emit(_ev.ProductEvent('tool_start', {
            'type': 'tool_start', 'tool_name': tool_name,
            'arguments': tool_args_text, 'index': index,
        }))
        await self.emit(_ev.ToolResultDelta(index, {'set': {}}))

    def _reset_stream_state(self) -> None:
        """本步 LLM 流累积态归零 —— 步顶（``_prepare_step``）与中途重发
        （``on_llm_stream_retry``）**共用这一份清单**，两处各自维护必然漂移：
        漏掉 reasoning_message_content 则重发的思考文本与半截拼成重复正文，漏掉
        _accumulated_tool_calls 则半截 tool_call 参数与重发内容 ``+=`` 成非法
        JSON，被用户按停止时原样写进打断快照。

        计时打点不在此列（步顶另行复位；重试时刻意保留，见 on_llm_stream_retry）。
        """
        self.assistant_message = ""
        self.reasoning_message_content = ""
        self.reasoning_started_ts = None
        self.reasoning_ended_ts = None
        self._stream_finish_reason = None
        self._last_step_usage = None
        self._last_stream_usage_raw = None
        self._accumulated_tool_calls = []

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
        self._reset_stream_state()
        tts = self.tts_synth
        if tts is not None:
            try:
                tts.abort()
            except Exception:
                logger.exception(f"[{self.request_id}] llm stream retry: tts abort failed")
            self.tts_synth = None

    @override
    async def on_chunk(self, chunk: Any) -> None:
        """原始 chunk：计时打点 / usage 捕获 / 正文累积 / TTS 喂流。"""
        mark = self.mark_timing
        timings: Dict[str, Any] = self.step_timings or {}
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
        if raw_usage is None:
            _chunk_as_dict = _as_dict_or_none(chunk)
            if _chunk_as_dict is not None:
                raw_usage = _chunk_as_dict.get("usage")
        if raw_usage is not None:
            self._last_stream_usage_raw = raw_usage
        parsed_usage = parse_usage_from_chunk_or_response(chunk)
        if parsed_usage:
            self._last_step_usage = parsed_usage
        if getattr(chunk, "choices", None):
            fr = getattr(chunk.choices[0], "finish_reason", None)
            if fr:
                self._stream_finish_reason = fr

        if has_text and delta is not None:
            txt = delta.content
            logger.info(
                f"[{self.request_id}] [TEXT流式] "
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
        if has_tool and delta is not None:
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

    @override
    async def before_tool(self, call: Any) -> ToolGate:  # pyright: ignore[reportIncompatibleMethodOverride] —— 内核基类 before_tool 返回 Tuple[bool, Any]，但基类唯一调用点 handle_tool_call 在本类被整体覆写（见下方 handle_tool_call），改走 ToolGate 富交互协议；基类版本的 (bool, Any) 调用约定在本子类实例上永不触发
        """per-slot staging（args 解析/malformed 判定）→ FlowDoc 门禁 / malformed 拒执行；
        DENY 槽补帧。"""
        i = int((self._dispatch_slot or 0))
        self._stage_tool_slot(i)
        gate = await self._gate_tool(call)
        if gate.action is ToolAction.DENY:
            # 内联 15542-15586 帧序：DENY 槽同样走 ready(改写后)/executing/tool_start/
            # 流开启 set{}，内核 DENY 短路不发这些帧 → 在此补齐
            tcd = self.tool_calls_dict or []
            _td: Dict[str, Any] = tcd[i] if i < len(tcd) else {"function": {}}
            _dt_fn: Dict[str, Any] = _td.get("function") or {}
            _name = _dt_fn.get("name") or ""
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
                    "created_at": datetime.now().isoformat(),
                    "msg_count_at_suspend": len([_m for _m in self.chat_messages if isinstance(_m, dict)]),  # pyright: ignore[reportUnnecessaryIsInstance] —— chat_messages 源自 Redis/JSON 落库回读，元素形状不受静态类型保证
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
                stage_authorization_suspend(self, index, _tcd, marker)
                return Interaction.suspend(marker)
        # 档 B 对话访问授权（未授权）：**真挂起**（与上同构）。request_conversation_access 与
        # subagent_get_session(flops 读任意对话) 共用这条路径（S-align 期一收敛）——两者返回
        # status=needs_authorization 即在此挂起，marker/emit 的 tool_name 用**实际工具名**，续起 run
        # 据 marker.tool_name 重跑发起它的工具（interrupt_helpers.apply_resume 已按 marker.tool_name 分派）。
        if (
            tool_name in ("request_conversation_access", "subagent_get_session", "subagent_continue")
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
                    "created_at": datetime.now().isoformat(),
                    "msg_count_at_suspend": len([_m for _m in self.chat_messages if isinstance(_m, dict)]),  # pyright: ignore[reportUnnecessaryIsInstance] —— chat_messages 源自 Redis/JSON 落库回读，元素形状不受静态类型保证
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
                }, ensure_ascii=False))
                stage_authorization_suspend(self, index, _tcd, marker)
                return Interaction.suspend(marker)
        return Interaction.proceed()

    @override
    async def build_tool_message(self, call: Any, result: Any) -> Optional[Dict[str, Any]]:
        """产品 tool 消息形态（ensure_ascii=False 的 JSON 序列化）。"""
        tcd = self.tool_calls_dict or []
        i = int((self.slot_index or 0))
        tool_call_id = tcd[i].get("id") if i < len(tcd) else getattr(call, "id", None)
        return {
            "role": "tool",
            "tool_call_id": tool_call_id,
            "content": json.dumps(result, ensure_ascii=False),
        }

    @override
    async def on_tool_result(self, call: Any, result: Any, index: int) -> None:
        """tool_call_done + CoWriter/CoPlanner 布局帧 → per-slot 副作用 → 槽位推进。"""
        _ok = not (isinstance(result, dict) and cast(Dict[str, Any], result).get("error"))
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
        # ── per-slot 副作用（inline 16034-16133 等价）：device touch / 附件 /
        # vision 收集 / skill 正文注入收集 ──
        if isinstance(result, dict):
            result = cast(Dict[str, Any], result)
            _tool_dev = str(result.get("device_id") or "").strip()
            if _tool_dev:
                _touch_conversation_mentioned_device(self.session.meta, device_id=_tool_dev)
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
                    _maybe_enqueue_video_preview(
                        user_id=self.user_id, conversation_id=self.conversation_id,
                        url=_att_url, filename=_att_name, mime_type=_att_mime,
                    )
        if tool_name in ("local_read_file", "local_browser_screenshot", "fetch_url"):
            # local_browser_screenshot / fetch_url 都复用 local_read_file 的图片形态结果
            # （kind=="image" + COS url），走同一条 agent 视觉注入路径，让下一轮 LLM 直接看到图。
            # fetch_url 批量时图片在 results 映射里，故用复数版收集。
            self.pending_agent_vision_attachments.extend(
                _extract_agent_vision_attachments_from_tool_result(result)
            )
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
        self._dispatch_slot = int((self._dispatch_slot or 0)) + 1

    @override
    async def on_cancelled(self) -> None:
        """取消收尾：流中/派发中 → 打断快照；步顶干净态 → 简单尾注 + 落库。"""
        if (
            self._in_dispatch
            or self.assistant_message
            or self.reasoning_message_content
            or self._accumulated_tool_calls
        ):
            self._persist_cancel_snapshot()
            return
        # 步顶干净态：补打断尾注 + 落库（原基类 on_cancelled 体）
        run_hooks = self.run_hooks
        conversation = (self.session.meta or {})
        self.chat_messages.append({"role": "assistant", "content": CHAT_INTERRUPT_MARK})
        self.llm_messages.append({"role": "assistant", "content": CHAT_INTERRUPT_MARK})
        if run_hooks is not None:
            run_hooks.persist_after_interrupt(conversation, self.chat_messages)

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

    @override
    async def build_reply(  # pyright: ignore[reportIncompatibleMethodOverride] —— 内核基类 build_reply 是零参 self-only 钩子，但基类唯一调用点 run_step 在本类被整体覆写（见下方 run_step），改走三参形态（text/reasoning/tool_calls 由本类 run_step 显式传入）；基类零参调用约定在本子类实例上永不触发
        self, text: str, reasoning: str, tool_calls: List[Any],
    ) -> Dict[str, Any]:
        """assistant 轮成型：纯文本轮（与 _assistant_with_reasoning 闭包 1:1）或
        工具调用轮（content=text or None + OpenAI dict tool_calls），键序一致。"""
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
        if last_meta:
            d.setdefault("metadata", {})["llm"] = last_meta
        return d

    async def _turn_end(self) -> TurnDecision:
        """收束点续跑判定（只在无工具步末进入 —— should_continue 的 had_tools 门禁
        保证）：穿插队列（内核 pending_input 钩子）→ turn-end drain（任务事件）→ AUTO。

        穿插优先于任务事件：它是用户显式的「现在就要」，排在自动化事件之前。
        待发队列不在此消费 —— 它起新一轮（见 pending_input 文档）。"""
        run_hooks = self.run_hooks
        conversation = (self.session.meta or {})

        # 1) 穿插队列：本 run 就地消费、续跑回应（arrival=injection，内联进工作块）
        arrived = await self.pending_input()
        if arrived:
            # 收束点历史已完整（收尾正文轮由 run_step 落过）：原样双写，不补任何轮次。
            for _umsg in arrived:
                self._append_turn(_umsg)
            try:
                # run 内落库：先 merge_meta 对齐根 key 手术式直写字段（active_chat_v2_run_id
                # 等），避免全量 SET 擦掉 —— 与 on_step_end 的落库同款纪律。
                _conversation_store.merge_meta(self.session.meta, self.user_id, self.conversation_id)
                self.session.meta["messages"] = self.chat_messages
                self.session.meta["updated_at"] = datetime.now().isoformat()
                _conversation_store.save(self.user_id, self.conversation_id, self.session.meta)
            except Exception as _e:
                logger.warning(f"[{self.request_id}] consume user_injection save failed: {_e}")
            logger.info(
                f"[{self.request_id}] {_time_offset(self.request_start_time)} "
                f"收束点消费穿插 {len(arrived)} 条 → 续跑同 run（复用 K_conv）"
            )
            # 帧形态与工具步间隔点投递一致（user_injection，内联进工作块），
            # 不是 send_queue_trigger —— 那是新一轮的起手帧。
            for _umsg in arrived:
                try:
                    await self.emit(_ev.ProductEvent('user_injection', {
                        'type': 'user_injection', 'content': _umsg.get('content'),
                        'arrival': 'injection', 'metadata': _umsg.get('metadata'),
                    }, ensure_ascii=False))
                except Exception:
                    pass
            return TurnDecision.keep_going()

        # 2) 后台任务事件
        if run_hooks is not None:
            drained = run_hooks.try_drain_at_turn_end(
                conversation, self.chat_messages, self.llm_messages,
            )
            if drained:
                for _te in drained:
                    try:
                        await self.emit(task_event_injection_sse(_te))
                    except Exception:
                        pass
                return TurnDecision.keep_going()

        return TurnDecision.auto()

    @override
    async def on_loop_end(self) -> None:
        """run 收尾：最终落库/usage_runs/标题 agent（_finish_run）→ usage 帧（终帧之前）。"""
        await self._finish_run()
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

    # ── 一步的产品步体（内核 Runner.loop() 驱动）──────────────────────────────
    #
    # 内核 loop() 的外层 while（取消 / step++ / should_continue / 收束）
    # 是唯一生产步循环；run_step 只承载**一步**的产品 wire 协议（ready 全前置、
    # 流式 delta、DENY 补帧、逐 chunk 取消时机、时间/布局帧…）—— 这些是 Flops
    # 前端契约，不进通用内核。emit 经 FlopsRunner.emit 序列化为 SSE 字节。
    # 生产固定配置内联：raise_llm_errors 恒 True（LLM 异常上抛给宿主归类）、
    # tools 恒 None（schemas 恒空，请求由钩子 build_request 构造）。

    @override
    async def run_step(self) -> bool:
        """一步 chat_v2 的编排（内核 run_step 覆写；**内核 loop() 驱动本方法**）——
        plan_step → stream_llm → build_reply → prepare_dispatch → (ready 全前置) →
        handle_tool_call* → on_step_end，全是内核钩子的直接调用。步循环
        （取消 / step++ / should_continue / 收束）归内核。

        与内核 run_step 的唯一结构差异：ToolCallReady 帧**全部先于任何派发**（产品
        前端契约）——故此处显式全前置后再逐个 handle_tool_call。

        返回 ``False`` = 流 / 派发途中被打断（内核 loop 发 on_cancelled + Cancelled）。
        挂起：handle_tool_call 置 ``self.suspend_marker`` + 发 Suspended、返回 False →
        本方法返回 True（内核 loop 见 suspend_marker → SUSPENDED）。plan.stop：置
        ``self.stopped_reason``、返回 True（内核 loop 发 LoopFinished + DONE）。
        """
        # 0) step plan：常态 / skip-LLM（恢复 + 桥接）/ 停止
        plan = await self.plan_step()
        if plan.stop:
            self.stopped_reason = plan.reason or "stop"
            return True

        if plan.skip_llm:
            # 产品已把 assistant.tool_calls 轮补进历史；这里只管派发。
            self.tool_calls = list(plan.tool_calls)
        else:
            # 1) 调 LLM 消费流（内核 stream_llm：退避重发编排 + consume_stream 覆写
            #    的 on_chunk/on_event/逐 chunk 取消）；False = 中途被打断，交内核 loop 收尾。
            if not await self.stream_llm():
                return False
            # 1.5) 静默救回（内核机制）：只思考不说话的步不落空 assistant 轮，
            #      内核 loop 直接追加一步带引导重发（prefill 续写 / system 提示）。
            if self.arm_reply_rescue():
                return True
            _rescued = self.reply_rescue
            self.absorb_reply_rescue()
            if _rescued is not None and _rescued.get("applied") and not self.tool_calls:
                # absorb 的产出（提升的正文 / prefill 拼回的开头 / 合并的思考）
                # 没经过流式通道 —— 每步累积器必须跟上，否则 _finish_run 的
                # 重落位（drop_kernel_appended_tail + land_final）会用流式累积
                # 的空正文把提升结果擦掉（2026-07-27 conv c2183859 真踩过）。
                if not (self.assistant_message or "") and (self.assistant_text or ""):
                    # 提升出来的正文在线端没收到过任何 token，补一帧完整 content
                    # delta 让直播中的前端立刻显示（prefill 拼回开头的场景不补 ——
                    # 缺的字在最前面，尾部补帧会错序，交给收尾 revision 对齐）。
                    await self.emit(_ev.TextDelta(self.assistant_text))
                self.assistant_message = self.assistant_text or ""
                self.reasoning_message_content = self.reasoning_text or ""
            # 2) 落 assistant 轮（build_reply 覆写；None → 内核兜底形态）
            assistant_msg = await self.build_reply(
                self.assistant_text, self.reasoning_text, self.tool_calls
            )
            if assistant_msg is None:  # pyright: ignore[reportUnnecessaryComparison] —— 内核基类 build_reply 契约允许返回 None（→ 内核兜底形态）；本类覆写恒返回 dict，保留防御式判断不做控制流精简
                assistant_msg = {"role": "assistant", "content": self.assistant_text or ""}
                if self.reasoning_text:
                    assistant_msg["reasoning_content"] = self.reasoning_text
                if self.tool_calls:
                    assistant_msg["tool_calls"] = [_tc_to_openai(tc) for tc in self.tool_calls]
            self._append_turn(assistant_msg)

        # 3) 派发预备：产品可改写整个派发列表 + 派发前落库
        tool_calls = self.tool_calls
        prepared = await self.prepare_dispatch(tool_calls)
        if prepared is not None:  # pyright: ignore[reportUnnecessaryComparison] —— 内核基类 prepare_dispatch 契约允许返回 None；本类覆写恒返回 list，保留防御式判断不做控制流精简
            tool_calls = list(prepared)
            self.tool_calls = tool_calls

        # 全部调用先行通告（参数完整 → waiting 态）：产品契约是 ready 帧全部先于任何执行
        for idx, call in enumerate(tool_calls):
            await self.emit(_ev.ToolCallReady(idx, call.function.name, call.function.arguments))

        # 4) 逐个派发（handle_tool_call 覆写：gate / 流式 / 交互 / 写回）
        for idx, call in enumerate(tool_calls):
            if self.run is not None and self.run.stop_requested:  # pyright: ignore[reportUnnecessaryComparison] —— 内核基类 self.run 构造后恒非 None，保留防御式判断不做控制流精简
                return False
            if not await self.handle_tool_call(idx, call):
                return True   # 挂起：本步到此，等续起

        # 5) step end（产品：history_revision / vision-inject / step 帧）
        had_tools = bool(tool_calls)
        self.had_tools = had_tools
        await self.on_step_end()
        if had_tools:
            await self.emit(_ev.StepCompleted(self.step))
        return True

    def _append_turn(self, msg: Dict[str, Any]) -> None:
        """assistant / tool 轮同时进 messages 与 llm_messages（双列表镜像）。"""
        self.chat_messages.append(msg)
        if self.llm_messages is not None and self.llm_messages is not self.chat_messages:  # pyright: ignore[reportUnnecessaryComparison] —— self.llm_messages 恒初始化为非 None 列表，保留防御式判断不做控制流精简
            self.llm_messages.append(msg)

    @override
    async def consume_stream(self, request: Dict[str, Any], acc: Any) -> bool:
        """一次尝试的流消费（内核 consume_stream 覆写）。False = 流中途被打断。

        产品差异只有一条：on_chunk 之后才逐 chunk 探测取消（与历史同时机）。整步
        重发的编排（退避 / LLMStreamRetrying / on_llm_stream_retry 复位）留在内核
        stream_llm —— 这里曾经覆写整个 stream_llm，把重试整个吃掉了（Issue #6）。

        LLM 异常照常上抛（生产恒 raise_llm_errors=True）：可重试者由内核退避重发，
        其余交宿主自己错误归类、落库并发错误帧。"""
        stream = await self.runtime.llm.acompletion(**request)  # pyright: ignore[reportOptionalMemberAccess] —— 未配置 llm 时的空指针属于宿主配置错误，交由调用方感知
        async for chunk in stream:
            await self.on_chunk(chunk)
            if self.run is not None and self.run.stop_requested:  # pyright: ignore[reportUnnecessaryComparison] —— 内核基类 self.run 构造后恒非 None，保留防御式判断不做控制流精简
                return False
            for event in acc.feed(chunk):
                event = await self.on_event(event)
                if event is not None:
                    await self.emit(event)
        return True

    @override
    async def handle_tool_call(self, index: int, call: Any) -> bool:
        """一次工具调用（内核 handle_tool_call 覆写）：gate → 流式执行 → 执行后交互
        → 整形 → 写回。False = 本轮挂起（停在等用户拍板处）。

        产品差异：ToolGate 可在门禁处直接 SUSPEND / DENY；执行经 _dispatch_streaming
        逐 delta 发 ToolResultDelta；ToolCallReady 由 run_step 全前置，此处不再发。"""
        gate = await self.before_tool(call)
        if gate.action is ToolAction.SUSPEND:
            self.suspend_marker = dict(gate.marker)
            await self.emit(_ev.Suspended(gate.marker))
            return False

        if gate.action is ToolAction.DENY:
            result = gate.result
        else:
            run_call = gate.effective_call or call
            await self.emit(_ev.ToolExecuting(index))
            await self.on_tool_executing(run_call, index)
            result: Any = None  # _dispatch_streaming 收尾恒 yield (None, result)，循环后必已重新赋值
            async for event, result in self._dispatch_streaming(run_call, index):
                if event is not None:
                    await self.emit(event)
            if isinstance(result, InteractionRequest):
                # 工具要问人（内核交互协议）。产品例外：子 agent 转呈的提问不挂起 —— 子 agent 会话
                # 正在执行端等这个答案，改为原地阻塞等（关挂起开关时独立提问同样原地等）。
                if result.kind == "ask_user_question" and (self.bridge_subagent_ctx or not SUSPEND_RESUME_USER_INPUT):
                    result = {"status": "presented", "questions": list(result.payload.get("questions") or [])}
                else:
                    return await self.suspend_for(run_call, index, result)
            iplan = await self.after_execute(run_call, result, index)
            if iplan.kind is InteractionKind.SUSPEND:
                self.suspend_marker = dict(iplan.marker)
                await self.emit(_ev.Suspended(iplan.marker))
                return False
            if iplan.kind is InteractionKind.WAIT and iplan.waiter is not None:  # 理论恒真：调用方仅在 kind is WAIT 时进这里，而 WAIT 恒带 waiter（见内核 Runner._await_interaction 同款判据）
                async for wevent, wresult in iplan.waiter:
                    if wevent is not None:
                        await self.emit(wevent)
                    if wresult is not _INTERACT_UNSET:
                        result = wresult
            elif iplan.result is not _INTERACT_UNSET:
                result = iplan.result

        result = await self.after_tool(call, result)
        tool_msg = await self.build_tool_message(call, result)
        if tool_msg is None:
            tool_msg = {
                "role": "tool",
                "tool_call_id": getattr(call, "id", None),
                "content": _result_to_content(result),
            }
        self._append_turn(tool_msg)
        ok = not (isinstance(result, dict) and cast(Dict[str, Any], result).get("error"))
        await self.emit(_ev.ToolResult(index, call.function.name, result, ok=ok))
        await self.on_tool_result(call, result, index)
        return True

    # ── should_continue：续跑判定（工具步直通；收束点走 _turn_end → TurnDecision）──

    @override
    async def should_continue(self) -> bool:
        # 工具步末：回合未收束，无条件续步。turn 级投递（待发队列 / turn-end task
        # drain）只属于真正的收束点 —— 曾因每步末都进 _turn_end，把待发消息消费在
        # 工具步末并补出空 assistant「损坏消息」（zombie bug）。间隔点级的投递
        # （穿插队列）已由 on_step_end → pending_step_input 处理。
        if self.had_tools:
            return True
        decision = await self._turn_end()
        return decision.should_continue(self.had_tools)

    async def _execute_tool_slot(self, call: Any, stream_sink: Any) -> Any:
        """内核 ToolExecutor seam 的本类实现（原 chat_dispatch._FlopsExecAdapter，
        scratch 三键随收编溶为实例属性）：补齐产品维度（当前打开的工具包 →
        tool_domains），并把工具的流式增量同时喂给打断快照累积器。"""
        self._tool_started_at = time.time()
        acc: Dict[str, Any] = {}
        self.acc_partial = acc
        _downstream = stream_sink

        def _sink(delta: Dict[str, Any]) -> None:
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
                registry=self.runtime.registry, session=self.session, runtime=self.runtime,
            ),
        )

    async def _dispatch_streaming(self, call: Any, idx: int):
        """一次带流式支持的工具执行（AgentLoop._dispatch 的移植）。

        执行经 stream_sink 每推一个 delta 便 yield 一条
        ``(ToolResultDelta, None)``，收尾 yield ``(None, result)`` 携带返回值。
        """
        q: "asyncio.Queue[Any]" = asyncio.Queue()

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
    """注入单事件 → SSE 字符串的产品序列化器（GAP-1）。emit 在此把内核事件对象翻成
    wire 字节；已是字符串的帧（迁移期未转换的）直接透传。"""
    global _event_to_wire
    _event_to_wire = fn


def set_server_version(v: str) -> None:
    global _server_version
    _server_version = str(v or "")




def set_session_log_opener(fn: Any) -> None:
    global _session_log_opener
    _session_log_opener = fn


# 执行端在途任务喊停（WS 传输是宿主部署事实）：startup 经 setter 注入。
# run.stop() 生效时经 Run.on_stop 触发 —— 检查点轮询只能停在边界，用户机器上
# 正在跑的子进程需要有人当场去 terminate（ARCHITECTURE.md §5 打断：Run.on_stop）。
_executor_inflight_cancel: Any = None


def set_executor_inflight_cancel(fn: Any) -> None:
    global _executor_inflight_cancel
    _executor_inflight_cancel = fn


# 侧栏刷新通知（进程内 SSE 基础设施在宿主）：startup 经 setter 注入。
_sidebar_refresh_notifier: Any = None


def set_sidebar_refresh_notifier(fn: Any) -> None:
    global _sidebar_refresh_notifier
    _sidebar_refresh_notifier = fn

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
        tools_json = json.dumps(available_tools, ensure_ascii=False)
        return len(tools_json), estimate_tokens(tools_json)
    except Exception as exc:
        logger.debug("context_projection_l1 tools schema size estimate failed: %s", exc)
        return None
