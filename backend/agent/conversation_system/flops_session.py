"""Flops 的框架 Session 子类：标题推导文案、截断守卫、产品 schema 锚定位。"""
from __future__ import annotations

from typing_extensions import override
from typing import Any, Dict, List, Optional

from flops_agent import Session
from flops_agent.entities.session import MessageNotFound

from .data.message import HistoryHead
from .message_list import MessageList
from .regenerate_prep import title_from_user_message
from agent.conversation_system.message_normalize import _is_standalone_user_turn  # pyright: ignore[reportPrivateUsage]


class AmbiguousTaskEvent(ValueError):
    """A legacy task id identifies more than one event message."""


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
        if isinstance(self.messages, MessageList):
            self.messages.bind_context(self.session_id, self.owner_id)
        else:
            self.messages = MessageList(
                self.messages, conversation_id=self.session_id, owner_id=self.owner_id,
            )
        #: 本会话最近一轮 run 的 id（Runner finalize 时盖；记忆蒸馏日志/锁用）
        self.last_run_id: str = ""
        self._history_head: Optional[HistoryHead] = self.messages.base_head
        # Only snapshot raw baseline IDs when constructed from an unbound list (tests / cold callers);
        # bound MessageList tracks history via O(1) HistoryHead + delta without scanning N items.
        self.persisted_message_ids: Optional[List[Optional[str]]] = (
            None
            if self.messages.base_head is not None
            else [self.message_id(m) for m in self.messages]
        )

    def contains_message(self, message_id: str) -> bool:
        """O(1) membership test for a message id in this session."""
        if not message_id:
            return False
        if isinstance(self.messages, MessageList):
            return self.messages.contains_id(message_id)
        return any(self.message_id(m) == message_id for m in self.messages)

    @override
    def append(self, message: Dict[str, Any]) -> Dict[str, Any]:
        """Append a message and derive a title only on the first user turn (early-exit O(1))."""
        self.messages.append(message)
        if self.is_user_turn(message):
            seen = 0
            for m in self.messages:
                if self.is_user_turn(m):
                    seen += 1
                    if seen > 1:
                        break
            if seen == 1:
                derived = self.derive_title(message)
                if derived:
                    self.title = derived
        return message

    @override
    def index_of(self, message_id: str) -> int:
        """Client anchors may name an id that storage reissued after a model-visible
        rewrite of the same message (edit, interrupt mark, continue). Follow the
        recorded successor chain; a discarded (regenerated/truncated) id still fails."""
        try:
            return super().index_of(message_id)
        except MessageNotFound:
            if not message_id or not self.owner_id:
                raise
            from .data.message import current_successor
            successor = current_successor(self.session_id, message_id, owner_id=self.owner_id)
            if successor is None:
                raise
            return super().index_of(successor)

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
    def has_tool_call(self, tool_call_id: str) -> bool:
        if super().has_tool_call(tool_call_id):
            return True
        for message in self.messages:
            metadata: Dict[str, Any] = message.get("metadata") or {}
            ids = metadata.get("protected_tool_call_ids")
            if (message.get("tool_calls_ciphertext") and isinstance(ids, list)
                    and tool_call_id in ids):
                return True
        return False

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

    def rewind_to_user_message(self, message_id: str, *, consent: bool = False) -> int:
        """Replay an acknowledged input even when no assistant was ever persisted."""
        index = self.index_of(message_id)
        if not self.is_user_turn(self.messages[index]):
            raise MessageNotFound("指定消息不是独立用户输入，请刷新后重试。")
        return self.truncate_after(message_id, consent=consent)

    def rewind_to_reply(self, message_id: str, *, consent: bool = False) -> int:
        """Resolve a clicked assistant against full canonical history, never a UI window.

        A visible turn can span resumed runs. Its input is the nearest independent
        user (including queue triggers) or non-injected task event before the reply.
        Injections are part of the answer, not independent regeneration boundaries.
        """
        index = self.index_of(message_id)
        if self.messages[index].get("role") != "assistant":
            raise MessageNotFound("指定消息不是当前对话中的助手回复，请刷新后重试。")
        metadata: Dict[str, Any] = self.messages[index].get("metadata") or {}
        anchor = metadata.get("background_event_anchor")
        if isinstance(anchor, str) and anchor:
            anchor_index = self.index_of(anchor)
            if anchor_index >= index or not self._is_task_event(self.messages[anchor_index]):
                raise MessageNotFound("后台事件回合锚点已失效，请刷新后重试。")
            return self.rewind_to_task_event(message_id=anchor, consent=consent)
        for i in range(index - 1, -1, -1):
            msg = self.messages[i]
            if self.is_user_turn(msg):
                # Existing companion and consent semantics apply without guessing
                # a global user ordinal from a paginated client view.
                return self.truncate_after(self.message_id(msg) or "", consent=consent)
            if self._is_task_event(msg) and msg.get("arrival") != "injection":
                return self.rewind_to_task_event(message_id=self.message_id(msg) or "", consent=consent)
        raise MessageNotFound("这条回复之前没有可重答的用户消息或后台事件，无法安全定位回合。")

    def locate_task_event(self, task_id: str) -> Optional[str]:
        """Legacy task anchors are accepted only when unique in this conversation."""
        wanted = str(task_id or "").strip()
        if not wanted:
            return None
        matches = [m for m in self.messages if self._is_task_event(m)
                   and str(m["task_event"].get("task_id") or "") == wanted]
        if len(matches) > 1:
            raise AmbiguousTaskEvent(
                "同一任务有多条后台提醒，无法确定要重新处理哪一条；"
                "请刷新客户端并点击具体提醒，使用消息 ID 重试。"
            )
        return self.message_id(matches[0]) if matches else None

    @staticmethod
    def _is_task_event(message: Dict[str, Any]) -> bool:
        return (message.get("role") == "user" and bool(message.get("isMeta"))
                and message.get("kind") == "task_event"
                and isinstance(message.get("task_event"), dict))

    def rewind_to_task_event(
        self, *, message_id: str = "", task_id: str = "", consent: bool = False,
    ) -> int:
        """Retain exactly the selected event; even adjacent meta messages are removed.

        Lookups are scoped to this session. Use the public truncate_before API
        on its successor, avoiding truncate_after's companion expansion.
        """
        anchor = message_id or self.locate_task_event(task_id)
        if not anchor:
            raise MessageNotFound("后台任务提醒不存在或已不在当前对话，请刷新后重试。")
        index = self.index_of(anchor)
        if not self._is_task_event(self.messages[index]):
            raise MessageNotFound("指定消息不是当前对话中的后台任务提醒。")
        if index + 1 == len(self.messages):
            return 0
        next_id = self.message_id(self.messages[index + 1])
        if not next_id:
            raise MessageNotFound("提醒后的消息缺少消息 ID，无法安全回退，请刷新后重试。")
        return self.truncate_before(next_id, consent=consent)

    def rewind_to_latest_turn(self, *, consent: bool = False) -> int:
        """Anchorless regenerate targets the latest independent user or non-injected task event."""
        for msg in reversed(self.messages):
            if self.is_user_turn(msg):
                return self.rewind_to_user_turn(-1, consent=consent)
            if self._is_task_event(msg) and msg.get("arrival") != "injection":
                return self.rewind_to_task_event(message_id=self.message_id(msg) or "", consent=consent)
        raise MessageNotFound("No user message to regenerate from")


__all__ = ["FlopsSession", "AmbiguousTaskEvent"]
