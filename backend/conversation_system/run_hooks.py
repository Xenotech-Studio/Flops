"""产品侧 agent-loop 生命周期钩子：step 持久化、回合收尾 drain、压缩调度、记忆管家。

本模块把 chat_v2 的 generate_response() 内两个闭包（`_persist_messages_after_interrupt`、
`_try_drain_task_events_at_turn_end`）以及 pre-loop 压缩 / post-loop 记忆管家调度抽成独立类，
通过 chat_v2 构造函数注入。chat_v2 内不再有内联闭包定义。
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime
from typing import Any

logger = logging.getLogger("server.conversation_hooks")


class RunLifecycleHooks:
    """chat_v2 agent-loop 生命周期钩子实现（纯产品侧，不进内核）。"""

    def __init__(
        self,
        *,
        conversation_store,            # ConversationStore
        redis_client_user,
        user_id: str,
        conversation_id: str,
        request_id: str,
        request_start_time: float,
        get_time_offset,                # callable(float) -> str
        pending_task_events_key,        # callable(str, str) -> str
        _drain_pending_task_events_into_messages,  # callable
        _assistant_with_reasoning,      # callable(str) -> dict
        schedule_async_compaction_if_idle,
        await_context_compaction_if_past_hard_limit,
        run_memory_steward_after_turn_sync,
        _run_memory_steward_background_serialized,
        key: str = "",                  # conversation redis key
        primary_cc: int = 0,
        tools_cc: int = 0,
        main_model_for_compress: str = "",
        conversation: dict | None = None,
    ):
        self._store = conversation_store
        self._redis = redis_client_user
        self._uid = user_id
        self._cid = conversation_id
        self._rid = request_id
        self._start = request_start_time
        self._offset = get_time_offset
        self._pending_key = pending_task_events_key
        self._drain_events = _drain_pending_task_events_into_messages
        self._assistant_msg = _assistant_with_reasoning
        self._sched_compaction = schedule_async_compaction_if_idle
        self._await_compaction = await_context_compaction_if_past_hard_limit
        self._memory_steward = _memory_steward_sync = run_memory_steward_after_turn_sync
        self._memory_steward_serialized = _run_memory_steward_background_serialized

        # pre-loop compaction params
        self._key = key
        self._primary_cc = primary_cc
        self._tools_cc = tools_cc
        self._main_model_cc = main_model_for_compress
        self._conv_ref = conversation  # mutable ref to chat_v2's conversation dict

    # ── pre-loop ──────────────────────────────────────────────

    async def schedule_compaction_pre_loop(self) -> None:
        """在 agent loop 进入前调度上下文压缩。"""
        if not self._conv_ref:
            return
        try:
            sched = self._sched_compaction(
                user_id=self._uid,
                conversation_id=self._cid,
                redis_client=self._redis,
                redis_key=self._key,
                main_model_id=self._main_model_cc,
                primary_system_l1_chars=self._primary_cc,
                tools_schema_l1_chars=self._tools_cc,
                request_id=self._rid,
                conversation_hint=self._conv_ref,
            )
            if sched in ("scheduled", "running"):
                logger.info(
                    f"[{self._rid}] {self._offset(self._start)} "
                    f"context_compress 异步状态: {sched}"
                )
        except Exception:
            pass

    async def await_compaction_pre_loop(self) -> None:
        """等待硬限制压缩（若 past hard limit 则阻塞）。"""
        if not self._conv_ref:
            return
        try:
            await self._await_compaction(
                user_id=self._uid,
                conversation_id=self._cid,
                redis_client=self._redis,
                redis_key=self._key,
                conversation=self._conv_ref,
                main_model_id=self._main_model_cc,
                primary_system_l1_chars=self._primary_cc,
            )
        except Exception:
            pass

    # ── step-level ───────────────────────────────────────────

    def persist_after_interrupt(
        self, conversation: dict, messages: list
    ) -> None:
        """持久化中断后的 conversation + messages（cancel / error / tool 结果后）。"""
        try:
            self._store.merge_meta(conversation, self._uid, self._cid)
            conversation["messages"] = messages
            conversation["updated_at"] = datetime.now().isoformat()
            self._store.save(self._uid, self._cid, conversation)
        except Exception as e:
            logger.error(
                f"[{self._rid}] {self._offset(self._start)} "
                f"中断后保存对话失败: {e}"
            )

    # ── turn-level ───────────────────────────────────────────

    def try_drain_at_turn_end(
        self,
        conversation: dict,
        messages: list,
        llm_messages: list,
        *,
        assistant_text: str = "",
        reasoning_text: str = "",
    ) -> list | None:
        """回合收尾：若 pending_task_events 非空则 drain 进 messages。

        返回 drain 的事件列表让调用点 yield task_event SSE + continue；空返回 None。
        """
        if not self._redis:
            return None
        try:
            if int(self._redis.llen(self._pending_key(self._uid, self._cid)) or 0) <= 0:
                return None
        except Exception:
            return None
        # 补上 assistant 回合（若未 append）
        _last = messages[-1] if messages else None
        if not (
            isinstance(_last, dict)
            and _last.get("role") == "assistant"
            and not _last.get("tool_calls")
        ):
            _amsg = self._assistant_msg(assistant_text or "")
            messages.append(_amsg)
            llm_messages.append(_amsg)
        drained = self._drain_events(
            self._uid, self._cid, messages, llm_messages=llm_messages
        )
        if not drained:
            return None
        try:
            conversation["messages"] = messages
            conversation["updated_at"] = datetime.now().isoformat()
            self._store.save(self._uid, self._cid, conversation)
        except Exception as _e:
            logger.warning(
                f"[{self._rid}] drain task_events at turn-end save failed: {_e}"
            )
        logger.info(
            f"[{self._rid}] {self._offset(self._start)} "
            f"回合收尾 drain {len(drained)} 条 task_event → 续跑同 run（复用 K_conv）"
        )
        return drained

    # ── post-loop ────────────────────────────────────────────

    def schedule_memory_steward_post_loop(
        self,
        *,
        final_conversation: dict,
        final_messages: list,
        bound_agent: str,
        model_for_user: str,
        chat_run_id: str,
        _extract_text_from_message_content,
    ) -> None:
        """记忆管理员 mini-agent：后台异步执行，不阻塞 SSE 结束。"""
        if (os.getenv("FLOPS_MEMORY_STEWARD") or "1").strip().lower() in (
            "0", "false", "off", "no",
        ):
            return
        _mem_agent_id = (
            str(final_conversation.get("bound_agent_id") or "").strip()
            or bound_agent
        )
        _msgs_steward = [
            {"role": m["role"], "content": _extract_text_from_message_content(m.get("content") or "")}
            for m in final_messages
            if m.get("role") in ("user", "assistant")
        ]
        if not _mem_agent_id or not _msgs_steward:
            return
        _today_iso = datetime.now().date().isoformat()
        asyncio.create_task(
            self._memory_steward_serialized(
                self._redis,
                self._uid,
                self._key,
                chat_run_id,
                _mem_agent_id,
                _msgs_steward,
                model_for_user,
                self._rid,
                self._start,
                _today_iso,
                self._offset,
                self._cid,
            )
        )
        logger.info(
            f"[{self._rid}] {self._offset(self._start)} "
            f"已调度记忆管理员后台任务（agent={_mem_agent_id}）"
        )
