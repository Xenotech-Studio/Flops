"""内核 Memory 协议的 Flops 实现 —— 记忆 seam 正式接上内核。

内核约定（flops_agent.entities.agent）：机制在内核（agent 有记忆、构建请求时被读、回合
结束后经 ``Agent.schedule_remember`` 后台更新、失败不影响本轮）；策略在产品
（存哪、用什么提示词蒸馏、要不要加密）。本模块就是策略侧：

- ``remember(session)`` = 记忆管理员（memory_system.steward，分阶段蒸馏四层记忆），
  一切输入从 session 自足推导（owner / meta.bound_agent_id / messages / 模型 /
  last_run_id），与旧 RunLifecycleHooks 旁路同参等价；
- ``recall`` 暂返空串：主对话的记忆注入仍在 prompts.build_chat_system_prompt
  （MEMORY / MEMORY_RECENT 直拼 system）——迁到内核 compose_request 是另一刀。

加密 agent：K_agent 在 contextvar 上，``schedule_remember`` 的 create_task 自动
copy_context，steward 里照常可用（与旧路径一致）。
"""
from __future__ import annotations

import os
import time
import uuid
from datetime import datetime
from typing import Any

import app_state
from flops_agent.entities.agent import Agent
from helpers.model_config import get_conversation_model
from tools.memory_steward import _run_memory_steward_background_serialized
from tools.message_normalize import _extract_text_from_message_content

from .flops_runner import _time_offset


def _steward_enabled() -> bool:
    return (os.getenv("FLOPS_MEMORY_STEWARD") or "1").strip().lower() not in (
        "0", "false", "off", "no",
    )


class FlopsMemory:
    async def recall(self, session: Any, *, query: Any = None) -> str:
        return ""

    async def remember(self, session: Any) -> None:
        if not _steward_enabled():
            return
        r = app_state.redis_client_user
        meta = session.meta or {}
        agent_id = str(meta.get("bound_agent_id") or "").strip()
        msgs = [
            {"role": m["role"], "content": _extract_text_from_message_content(m.get("content") or "")}
            for m in (session.messages or [])
            if m.get("role") in ("user", "assistant")
        ]
        if r is None or not agent_id or not msgs:
            return
        uid = session.owner_id
        cid = session.session_id
        await _run_memory_steward_background_serialized(
            r,
            uid,
            f"conversation:{uid}:{cid}",
            str(getattr(session, "last_run_id", "") or ""),
            agent_id,
            msgs,
            get_conversation_model(uid, meta) or "",
            uuid.uuid4().hex[:8],
            time.time(),
            datetime.now().date().isoformat(),
            _time_offset,
            cid,
        )


def flops_identity() -> Agent:
    """进程级 Agent 实例：现阶段只承载记忆 seam（人设/工具组装仍在 prompts 侧，
    compose_request 未接——per-conversation 的 bound agent 身份由 memory 实现
    从 session.meta 自取）。"""
    return Agent(memory=FlopsMemory())


__all__ = ["FlopsMemory", "flops_identity"]
