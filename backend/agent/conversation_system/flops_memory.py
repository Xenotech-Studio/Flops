"""框架 Memory 协议的 Flops 实现 —— 记忆 seam 正式接上框架。

框架约定（flops_agent.entities.agent）：机制在框架（agent 有记忆、构建请求时被读、回合
结束后经 ``Agent.schedule_remember`` 后台更新、失败不影响本轮）；策略在产品
（存哪、用什么提示词蒸馏、要不要加密）。本模块就是策略侧：

- ``remember(session)`` = 记忆管理员（memory_system.steward，分阶段蒸馏四层记忆），
  一切输入从 session 自足推导（owner / meta.bound_agent_id / messages / 模型 /
  last_run_id）；
- ``recall(session)`` = 记忆段（MEMORY / MEMORY_RECENT，与运行时简报去重），供
  ``FlopsRunner.build_system_prompt`` 组织进 system；
- :class:`FlopsAgent` 覆写框架 ``Agent.persona``：人设（SOUL）按会话绑定 agent 从
  **同一个记忆命名空间**动态读 —— Flops 没有静态 instructions。

加密 agent：K_agent 在 contextvar 上，``schedule_remember`` 的 create_task 自动
copy_context，steward 里照常可用（与旧路径一致）。
"""
from __future__ import annotations

from typing_extensions import override
import os
import time
import uuid
from typing import Any, Dict, Optional

from infra import redis_clients
from infra.time_policy import user_local_date
from flops_agent import Agent, LLMStreamClient, Query, Session
from agent.llm_system.request_capture import auxiliary_origin
from agent.llm_system.model_config import get_conversation_model
from agent.memory_system.steward_tasks import (
    _run_memory_steward_background_serialized,  # pyright: ignore[reportPrivateUsage]
)
from agent.conversation_system.message_normalize import (
    _extract_text_from_message_content,  # pyright: ignore[reportPrivateUsage]
)
from .message_crypto import ENCRYPTED_FIELDS
from .agent_run_crypto import active_agent_run_crypto
from .protected_reply import active_run_authorization

from .flops_runner import _time_offset  # pyright: ignore[reportPrivateUsage]


def _steward_enabled() -> bool:
    return (os.getenv("FLOPS_MEMORY_STEWARD") or "1").strip().lower() not in (
        "0", "false", "off", "no",
    )


class FlopsMemory:
    def __init__(self, llm: LLMStreamClient | None = None) -> None:
        self._llm = llm

    async def recall(
        self, session: Optional[Session], *, query: Optional[Query] = None,
        agent_id: str = "", reference_text: str = "", window_tokens: int = 0,
    ) -> str:
        """读 agent 记忆，返回注入 system 的记忆段。

        字节与迁移前 prompts 侧 `get_agent_memory_system_section_text` 逐字相同 ——
        产品扩展 kwarg：``agent_id`` 由调用点显式给（= session.meta.bound_agent_id
        或 runner 的 bound_agent 兜底），``reference_text`` 是与运行时简报去重的参照
        （每步变；框架 Memory 签名没有这个槽，所以 FlopsRunner 直调本 seam 传入）。
        加密 agent 缺 K_agent 的降级 + 拒读防误写在 get_agent_memory_system_section_text
        内部已处理（决策②：框架照产品）。
        ``window_tokens``（产品扩展 kwarg）= 当前模型窗口，>0 时长期/近期按窗口等比上限
        裁注入版本（存储不动），见 storage.get_agent_memory_system_section_text。
        """
        from agent.identity_system.storage import get_agent_memory_system_section_text
        r = redis_clients.redis_client_user
        if session is None:
            return ""
        baid = (agent_id or "").strip() or str((session.meta or {}).get("bound_agent_id") or "").strip()
        if r is None or not baid:
            return ""
        return get_agent_memory_system_section_text(
            r, session.owner_id, baid, extra_reference_text=reference_text,
            window_tokens=window_tokens,
        )

    async def remember(self, session: Session) -> None:
        from .message_list import collect_recent_messages_async

        llm = self._llm
        if llm is None or not _steward_enabled():
            return
        r = redis_clients.redis_client_user
        meta = session.meta or {}
        agent_id = str(meta.get("bound_agent_id") or "").strip()
        if r is None or not agent_id:
            return

        def _is_steward_msg(m: Dict[str, Any]) -> bool:
            return (
                m.get("role") in ("user", "assistant")
                and not any(m.get(cipher) for _, cipher in ENCRYPTED_FIELDS)
            )

        uid = session.owner_id
        cid = session.session_id
        run_id = str(getattr(session, "last_run_id", "") or "")
        request_id = uuid.uuid4().hex[:8]
        origin = auxiliary_origin(
            uid, cid, run_id, request_id, meta.get("k_conv_blob"), encrypted=bool(meta.get("encrypted")),
        )

        # steward._format_dialog_for_steward only consumes messages[-14:].
        recent = await collect_recent_messages_async(
            session.messages or (), _is_steward_msg, limit=14,
        )
        msgs = [
            {"role": m["role"], "content": _extract_text_from_message_content(m.get("content") or "")}
            for m in recent
        ]
        if not msgs:
            return
        authorization = active_run_authorization.get()
        scope = active_agent_run_crypto.get()
        authorization_check = scope or authorization
        if authorization is not None and (authorization.binding_revision[0] != agent_id
                or authorization_check is None or not authorization_check.authorized(r)):
            return
        await _run_memory_steward_background_serialized(
            r,
            uid,
            f"conversation:{uid}:{cid}",
            run_id,
            agent_id,
            msgs,
            get_conversation_model(uid, meta) or "",
            request_id,
            time.time(),
            user_local_date(r, uid).isoformat(),
            _time_offset,
            cid,
            llm=llm,
            origin=origin,
            still_authorized=(lambda: authorization_check.authorized(r)) if authorization_check is not None else None,
        )


class FlopsAgent(Agent):
    """Flops 的身份。进程级一个实例（server.py 装配时挂 ``runtime.agent``）。

    人设不是静态 instructions：SOUL 与 MEMORY 同存 `agent:{uid}:{aid}` 命名空间，按会话
    绑定的 agent 每步动态读（:meth:`persona`）；记忆经 :class:`FlopsMemory`；组织进 system
    由 ``FlopsRunner.build_system_prompt`` 负责。绑定 agent 的身份两者都从 session.meta
    自取（挂 ``session.agent`` 是下一步）。"""

    @override
    async def persona(
        self, session: Optional[Session], *, query: Optional[Query] = None,
        agent_id: str = "", window_tokens: int = 0,
    ) -> str:
        """人设段 = 【用户 SOUL】+ 身份衔接。字节与迁移前
        `build_chat_system_prompt_content` 的前两段逐字相同（golden system 锁）。
        ``agent_id`` / ``window_tokens`` 产品扩展 kwarg，语义同 :meth:`FlopsMemory.recall`；
        window_tokens>0 时 SOUL 按窗口等比上限做头尾保留裁剪（存储不动）。"""
        from agent.identity_system.storage import (
            ensure_agent_soul_file_exists,
            get_soul_text_for_agent,
            soul_text_for_injection,
        )
        from agent.llm_system.prompts import (
            _SOUL_DEFER_IDENTITY_LEAD,  # pyright: ignore[reportPrivateUsage]
            format_user_soul_system_section,
        )
        if session is None:
            return ""
        r = redis_clients.redis_client_user
        baid = (agent_id or "").strip() or str((session.meta or {}).get("bound_agent_id") or "").strip()
        ensure_agent_soul_file_exists(r, session.owner_id, baid)
        soul = soul_text_for_injection(get_soul_text_for_agent(r, session.owner_id, baid), window_tokens)
        return format_user_soul_system_section(soul) + _SOUL_DEFER_IDENTITY_LEAD


__all__ = ["FlopsAgent", "FlopsMemory"]
