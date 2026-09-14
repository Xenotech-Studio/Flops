"""Flops 的框架 Session 子类：标题推导文案、截断守卫、产品 schema 锚定位。"""
from __future__ import annotations

from typing_extensions import override
from typing import Any, Dict, Optional

from flops_agent import Session

from .regenerate_prep import title_from_user_message
from agent.conversation_system.message_normalize import _is_standalone_user_turn  # pyright: ignore[reportPrivateUsage]


class FlopsSession(Session):
    #: Flops wire/storage message schema stays unchanged at the product boundary.
    external_id_field = "_msg_id"
    system_marker_field = "isMeta"
    opened_packages_field = "opened_tool_packages"
    open_package_action_name = "open_tool_packages"
    close_package_action_name = "close_tool_packages"
    #: 会话活跃 run 标记（框架在 run 生命周期点维护）映射到 Flops 遗留 wire 字段名，
    #: 前端 hydrate / 侧栏快照 / 跨设备 follow 读的就是这两个根 meta 键，零协议变化。
    #: 产品层遗留写者（_chat_v2_write_active_run_meta / teardown cleaner）暂与框架
    #: 并存（幂等），退役记在 kernel TODO「按会话查活跃 run 便捷面」。
    active_run_field = "active_chat_v2_run_id"
    active_run_started_field = "active_chat_v2_run_started_at"
    #: 挂起标记同族映射：由框架维护（挂起决策点 mark / run 收束守卫清），存会话
    #: meta。旧独立 Redis key 的过渡期回落与双清垫片已于 2026-09-07 退役。
    suspended_field = "pending_user_interaction"
    #: 技能激活临时叠加的包（invoke_skill 写、技能退出清）→ 框架"叠加包"字段。
    overlay_packages_field = "skill_tool_package_overlay"

    @override
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        # 截断防误伤守卫默认开：会丢用户产出的截断必须显式 consent（端点把
        # TruncationNeedsConsent 翻成 409 确认流）。
        kwargs.setdefault("guard_user_message_loss", True)
        super().__init__(*args, **kwargs)
        #: 本会话最近一轮 run 的 id（Runner finalize 时盖；记忆蒸馏日志/锁用）
        self.last_run_id: str = ""

    @override
    def truncate_tool_calls_after(self, tool_call_id: str) -> Optional[int]:
        """挂起截尾（框架）之外，清掉那条 assistant 上残留的旧 tool_calls 密文：否则落库时
        encrypt_message_for_storage 判「密文 canonical、丢弃明文」，把刚截断的明文 tool_calls 丢掉、
        保留旧密文 → 挂起的 tool_call 落库丢失 → 续起认定无可续、agent 卡死。"""
        cut_at = super().truncate_tool_calls_after(tool_call_id)
        if cut_at is not None:
            msg: Dict[str, Any] = self.messages[cut_at]
            msg.pop("tool_calls_ciphertext", None)
        return cut_at

    @override
    def is_user_turn(self, message: Dict[str, Any]) -> bool:
        """「独立用户回合」的产品口径——必须与前端 after_user_index 计数一致，
        否则 rewind_to_user_turn / 截断 consent 守卫会误判「非最新」（凭空弹确认）。

        比框架默认多排除一条：``arrival == "injection"``（待发队列/后台事件穿插进
        某条 assistant 回合、前端不另起独立气泡，故不计入 after_user_index）。
        isMeta（附件/引用/task_event）两边都排除。见
        tools.message_normalize._is_standalone_user_turn（同一口径的唯一来源）。"""
        return _is_standalone_user_turn(message)

    @override
    def derive_title(self, message: Dict[str, Any]) -> str:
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
                m.get("kind") == "task_event"
                and isinstance(m.get("task_event"), dict)
                and str(m["task_event"].get("task_id") or "") == wanted
            ):
                return self.message_id(m)
        return None


__all__ = ["FlopsSession"]
