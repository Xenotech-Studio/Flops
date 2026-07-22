"""Flops 的内核 Session 子类：标题推导文案、截断守卫、产品 schema 锚定位。"""
from __future__ import annotations

from typing import Optional

from flops_agent.session import Session

from .regenerate_prep import title_from_user_message


class FlopsSession(Session):
    def __init__(self, *args, **kwargs):
        # 截断防误伤守卫默认开：会丢用户产出的截断必须显式 consent（端点把
        # TruncationNeedsConsent 翻成 409 确认流）。
        kwargs.setdefault("guard_user_message_loss", True)
        super().__init__(*args, **kwargs)
        #: 本会话最近一轮 run 的 id（Runner finalize 时盖；记忆蒸馏日志/锁用）
        self.last_run_id: str = ""

    def derive_title(self, message: dict) -> str:
        return title_from_user_message(message.get("content"))

    def locate_task_event(self, task_id: str) -> Optional[str]:
        """按 task_id 定位 task_event 消息（trigger「重新处理」的锚），返回消息 id。

        task_event 是 Flops 的消息 schema，所以住在产品 Session 子类上；
        找不到（或消息无 id）返回 None，HTTP 语义由端点翻译。"""
        wanted = str(task_id or "").strip()
        if not wanted:
            return None
        for m in self.messages:
            if (
                isinstance(m, dict)
                and m.get("kind") == "task_event"
                and isinstance(m.get("task_event"), dict)
                and str(m["task_event"].get("task_id") or "") == wanted
            ):
                return self.message_id(m)
        return None


__all__ = ["FlopsSession"]
