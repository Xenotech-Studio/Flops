"""产品侧 agent-loop 生命周期钩子：step 持久化、回合收尾 drain、压缩调度、记忆管家。

本模块把 chat_v2 的 generate_response() 内两个闭包（`_persist_messages_after_interrupt`、
`_try_drain_task_events_at_turn_end`）以及 pre-loop 压缩 / post-loop 记忆管家调度抽成独立类，
通过 chat_v2 构造函数注入。chat_v2 内不再有内联闭包定义。
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger("server.conversation_hooks")


class RunLifecycleHooks:
    """chat_v2 agent-loop 生命周期钩子实现（纯产品侧，不进内核）。"""

    def __init__(
        self,
        *,
        conversation_store: Any,            # ConversationStore
        redis_client_user: Any,
        user_id: str,
        conversation_id: str,
        request_id: str,
        request_start_time: float,
        get_time_offset: Callable[[float], str],
        pending_task_events_key: Callable[[str, str], str],
        _drain_pending_task_events_into_messages: Callable[..., Any],
        _assistant_with_reasoning: Any = None,  # 已废弃（filler 随 zombie bug 修复移除），兼容保留
        schedule_async_compaction_if_idle: Callable[..., Any],
        await_context_compaction_if_past_hard_limit: Callable[..., Any],
        key: str = "",                  # meta redis key
        primary_cc: int = 0,
        tools_cc: int = 0,
        main_model_for_compress: str = "",
        meta: Optional[Dict[str, Any]] = None,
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

        # pre-loop compaction params
        self._key = key
        self._primary_cc = primary_cc
        self._tools_cc = tools_cc
        self._main_model_cc = main_model_for_compress
        self._conv_ref = meta  # mutable ref to chat_v2's meta dict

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
                meta=self._conv_ref,
                main_model_id=self._main_model_cc,
                primary_system_l1_chars=self._primary_cc,
            )
        except Exception:
            pass

    # ── step-level ───────────────────────────────────────────

    def persist_after_interrupt(
        self, meta: Dict[str, Any], messages: List[Any]
    ) -> None:
        """持久化中断后的 meta + messages（cancel / error / tool 结果后）。"""
        try:
            self._store.merge_meta(meta, self._uid, self._cid)
            meta["messages"] = messages
            meta["updated_at"] = datetime.now().isoformat()
            self._store.save(self._uid, self._cid, meta)
        except Exception as e:
            logger.error(
                f"[{self._rid}] {self._offset(self._start)} "
                f"中断后保存对话失败: {e}"
            )

    # ── turn-level ───────────────────────────────────────────

    def try_drain_at_turn_end(
        self,
        meta: Dict[str, Any],
        messages: List[Any],
        llm_messages: List[Any],
        *,
        assistant_text: str = "",
        reasoning_text: str = "",
    ) -> Optional[List[Any]]:
        """收束点：若 pending_task_events 非空则 drain 进 messages。

        只在真正的收束点被调（FlopsRunner.should_continue 的 had_tools 门禁），
        此刻收尾正文轮已由 run_step 落进历史 —— 直接 append 任务事件即合法，
        **不补造 assistant 轮**（旧「补上 assistant 回合」逻辑在工具步末会造出
        空 assistant 落库成永久「损坏消息」，已随 zombie bug 修复移除；
        assistant_text/reasoning_text 参数仅为兼容旧调用保留）。

        返回 drain 的事件列表让调用点 yield task_event SSE + continue；空返回 None。
        """
        if not self._redis:
            return None
        try:
            if int(self._redis.llen(self._pending_key(self._uid, self._cid)) or 0) <= 0:
                return None
        except Exception:
            return None
        drained = self._drain_events(
            self._uid, self._cid, messages, llm_messages=llm_messages
        )
        if not drained:
            return None
        try:
            # run 内落库：先 merge_meta 对齐根 key 上手术式直写的字段
            # （active_chat_v2_run_id 等），避免全量 SET 把它们擦掉。
            self._store.merge_meta(meta, self._uid, self._cid)
            meta["messages"] = messages
            meta["updated_at"] = datetime.now().isoformat()
            self._store.save(self._uid, self._cid, meta)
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

    # （schedule_memory_steward_post_loop 已退役：记忆蒸馏经内核 seam ——
    #   Runner.finalize → Agent.schedule_remember → FlopsMemory.remember。）

