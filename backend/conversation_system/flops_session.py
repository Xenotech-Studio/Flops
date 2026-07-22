"""Flops 的内核 Session 子类：标题推导的产品文案（多模态 fallback）。"""
from __future__ import annotations

from flops_agent.session import Session

from .regenerate_prep import title_from_user_message


class FlopsSession(Session):
    def derive_title(self, message: dict) -> str:
        return title_from_user_message(message.get("content"))


__all__ = ["FlopsSession"]
