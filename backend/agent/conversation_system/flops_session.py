"""Flops 的框架 Session 子类：标题推导文案、截断守卫、产品 schema 锚定位与窗口化意图查询。"""
from __future__ import annotations

from typing_extensions import override
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, cast

from flops_agent import Session
from flops_agent.entities.session import MessageNotFound

from agent.crypto_system.crypto_context import get_active_kconv
from .agent_run_crypto import message_scope
from .data import hybrid_store, message as message_data
from .data.message import HistoryHead
from .message_list import MessageList, _is_on_running_event_loop  # pyright: ignore[reportPrivateUsage]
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
    active_run_field = "active_chat_v2_run_id"
    active_run_started_field = "active_chat_v2_run_started_at"
    #: 挂起标记同族映射：由框架维护（挂起决策点 mark / run 收束守卫清），存会话 meta。
    suspended_field = "pending_user_interaction"
    #: 技能激活临时叠加的包（invoke_skill 写、技能退出清）→ 框架"叠加包"字段。
    overlay_packages_field = "skill_tool_package_overlay"
    rewind_anchor_id: str | None = None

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
        self._cached_has_tool_activity: Optional[bool] = None
        self._cached_has_protected_history: Optional[bool] = None
        self._rewind_dropped_tool_calls: Optional[bool] = None
        # Only snapshot raw baseline IDs when constructed from an unbound list (tests / cold callers);
        # bound MessageList tracks history via O(1) HistoryHead + delta without scanning N items.
        self.persisted_message_ids: Optional[List[Optional[str]]] = (
            None
            if self.messages.base_head is not None
            else [self.message_id(m) for m in self.messages]
        )

    def _windowed_ml(self) -> Optional[MessageList]:
        if isinstance(self.messages, MessageList) and self.messages.is_windowed:
            return self.messages
        return None

    def _storage_index_at_logical(self, logical_index: int) -> Optional[int]:
        ml = self._windowed_ml()
        if ml is None or ml.base_head is None:
            return None
        slot = message_data.canonical_slot_at_logical_index(
            self.session_id,
            logical_index,
            owner_id=self.owner_id,
            canonical_count=ml.base_head.canonical_count,
        )
        return slot[1] if slot is not None else None

    @override
    def get_message(self, message_id: str) -> Optional[Dict[str, Any]]:
        """Return a message by ``_msg_id`` without scanning an unloaded prefix."""
        if not message_id:
            return None
        ml = self._windowed_ml()
        if ml is None:
            return super().get_message(message_id)
        # 1. Search loaded active window newest-first (zero I/O).
        for i in range(len(ml) - 1, ml.window_start - 1, -1):
            msg = ml[i]
            if self.message_id(msg) == message_id:
                return msg
        # 2. Search point cache (zero I/O).
        for idx in ml.point_cache_indices:
            msg = ml[idx]
            if self.message_id(msg) == message_id:
                return msg
        # 3. Bound SQLite PK lookup + point load (off-loop).
        if ml.base_head is None or not self.session_id:
            return None
        loc = message_data.canonical_logical_index_of_msg_id(
            self.session_id, message_id, owner_id=self.owner_id,
        )
        if loc is None:
            return None
        logical_idx = loc[0]
        if 0 <= logical_idx < min(len(ml), ml.delta().tail_cut):
            return ml[logical_idx]
        return None

    @override
    def contains_message(self, message_id: str) -> bool:
        """O(1) membership test for a message id in this session."""
        if not message_id:
            return False
        if isinstance(self.messages, MessageList):
            return self.messages.contains_id(message_id)
        return any(self.message_id(m) == message_id for m in self.messages)

    async def existing_message_ids_async(self, message_ids: Sequence[str]) -> Set[str]:
        """Bounded async membership check offloading only read-only prefix PK lookup."""
        if not message_ids:
            return set()
        for _attempt in range(3):
            msgs = self.messages
            if isinstance(msgs, MessageList):
                found = await msgs.existing_ids_async(message_ids)
                if self.messages is msgs:
                    return found
                continue
            wanted = {mid for mid in message_ids if mid}
            return {
                mid
                for m in msgs
                if (mid := self.message_id(m)) is not None and mid in wanted
            }
        msgs_final = self.messages
        if isinstance(msgs_final, MessageList):
            loaded_final, missing_final = msgs_final.loaded_existing_ids(message_ids)
            if not missing_final:
                return loaded_final
            raise RuntimeError("session.messages was replaced concurrently during ID lookup")
        wanted = {mid for mid in message_ids if mid}
        return {
            mid
            for m in msgs_final
            if (mid := self.message_id(m)) is not None and mid in wanted
        }

    @override
    def _is_first_user_turn(self) -> bool:
        ml = self._windowed_ml()
        if ml is None:
            return super()._is_first_user_turn()
        seen = 0
        for i in range(ml.window_start, len(ml)):
            if self.is_user_turn(ml.raw_at(i)):
                seen += 1
                if seen > 1:
                    return False
        if seen != 1:
            return False
        # Summarized prefix exists: avoid event-loop sync I/O if title is already derived.
        if self.title:
            return False
        if _is_on_running_event_loop():
            return False
        if ml.base_head is not None and self.session_id:
            before_pos = self._storage_index_at_logical(ml.window_start)
            prefix_turns = message_data.count_user_turns_in_db(
                self.session_id,
                max_storage_index=(before_pos - 1) if before_pos is not None else None,
                owner_id=self.owner_id,
            )
            return prefix_turns == 0
        return False

    @override
    def append(self, message: Dict[str, Any]) -> Dict[str, Any]:
        """Append a message and derive a title only on the first user turn."""
        self.messages.append(message)
        if self.is_user_turn(message) and self._is_first_user_turn():
            derived = self.derive_title(message)
            if derived:
                self.title = derived
        if message.get("role") == "tool" or message.get("tool_calls") or message.get("tool_calls_ciphertext"):
            self._cached_has_tool_activity = True
        if message_scope(message) is not None:
            self._cached_has_protected_history = True
        return message

    @override
    def index_of(self, message_id: str) -> int:
        """Client anchors may name an id that storage reissued after a model-visible
        rewrite of the same message (edit, interrupt mark, continue). Follow the
        recorded successor chain; a discarded (regenerated/truncated) id still fails."""
        if not message_id:
            raise MessageNotFound(f"message {message_id!r} not in session {self.session_id!r}")
        ml = self._windowed_ml()
        if ml is None:
            try:
                return super().index_of(message_id)
            except MessageNotFound:
                if not self.owner_id:
                    raise
                successor = message_data.current_successor(
                    self.session_id, message_id, owner_id=self.owner_id,
                )
                if successor is None:
                    raise
                return super().index_of(successor)

        # 1. Search loaded window newest-first.
        for i in range(len(ml) - 1, ml.window_start - 1, -1):
            if self.message_id(ml.raw_at(i)) == message_id:
                return i
        # 2. Search point cache.
        for idx in ml.point_cache_indices:
            if self.message_id(ml.raw_at(idx)) == message_id:
                return idx
        # 3. Resolve via SQLite PK + indexed count (with successor fallback).
        if ml.base_head is not None and self.session_id:
            tail_cut = min(len(ml), ml.delta().tail_cut)
            loc = message_data.canonical_logical_index_of_msg_id(
                self.session_id, message_id, owner_id=self.owner_id,
            )
            if loc is not None and 0 <= loc[0] < tail_cut:
                return loc[0]
            if self.owner_id:
                successor = message_data.current_successor(
                    self.session_id, message_id, owner_id=self.owner_id,
                )
                if successor is not None:
                    for i in range(len(ml) - 1, ml.window_start - 1, -1):
                        if self.message_id(ml.raw_at(i)) == successor:
                            return i
                    loc2 = message_data.canonical_logical_index_of_msg_id(
                        self.session_id, successor, owner_id=self.owner_id,
                    )
                    if loc2 is not None and 0 <= loc2[0] < tail_cut:
                        return loc2[0]
        raise MessageNotFound(f"message {message_id!r} not in session {self.session_id!r}")

    @override
    def _count_user_turns_from(self, idx: int) -> int:
        ml = self._windowed_ml()
        if ml is None or idx >= ml.window_start:
            return super()._count_user_turns_from(idx)
        # Split count: [idx, window_start) via indexed SQLite COUNT, [window_start, len) in memory.
        count = 0
        for i in range(ml.window_start, len(ml)):
            if self.is_user_turn(ml.raw_at(i)):
                count += 1
        if ml.base_head is not None and self.session_id:
            min_pos = self._storage_index_at_logical(max(0, idx))
            win_pos = self._storage_index_at_logical(ml.window_start)
            if min_pos is not None:
                count += message_data.count_user_turns_in_db(
                    self.session_id,
                    min_storage_index=min_pos,
                    max_storage_index=(win_pos - 1) if win_pos is not None else None,
                    owner_id=self.owner_id,
                )
            return count
        return super()._count_user_turns_from(idx)

    @override
    def user_turns(self) -> List[int]:
        """Return logical indices of standalone user turns without decrypting unloaded history."""
        ml = self._windowed_ml()
        if ml is None or ml.base_head is None or not self.session_id:
            return super().user_turns()
        prefix_limit = min(len(ml), ml.window_start)
        indices = (
            message_data.list_user_turn_logical_indices_in_db(
                self.session_id,
                max_count=prefix_limit,
                owner_id=self.owner_id,
            )
            if prefix_limit > 0
            else []
        )
        for i in range(ml.window_start, len(ml)):
            if self.is_user_turn(ml.raw_at(i)):
                indices.append(i)
        return indices

    @override
    def _truncate(self, idx: int, message_id: str, consent: bool) -> int:
        # Check (bounded) whether any dropped message carries assistant tool calls BEFORE
        # deleting from messages, so persist_rewound_history can skip a full-history
        # replay_opened_tool_packages scan when no tool-calling assistant was truncated.
        dropped_tc = False
        total = len(self.messages)
        if 0 <= idx < total:
            ml = self._windowed_ml()
            if ml is None:
                for i in range(idx, total):
                    m = self.messages[i]
                    if m.get("role") == "assistant" and (
                        m.get("tool_calls") or m.get("tool_calls_ciphertext")
                    ):
                        dropped_tc = True
                        break
            else:
                tail_start = max(idx, ml.window_start)
                for i in range(tail_start, total):
                    m = ml.raw_at(i)
                    if m.get("role") == "assistant" and (
                        m.get("tool_calls") or m.get("tool_calls_ciphertext")
                    ):
                        dropped_tc = True
                        break
                if not dropped_tc and idx < ml.window_start:
                    if ml.base_head is not None and self.session_id:
                        min_pos = self._storage_index_at_logical(idx)
                        win_pos = self._storage_index_at_logical(ml.window_start)
                        if min_pos is not None:
                            dropped_tc = message_data.has_assistant_tool_calls_in_range(
                                self.session_id,
                                min_storage_index=min_pos,
                                max_storage_index=(win_pos - 1) if win_pos is not None else None,
                                owner_id=self.owner_id,
                            )
                        else:
                            dropped_tc = True
                    else:
                        dropped_tc = True
        dropped = super()._truncate(idx, message_id, consent)
        self.rewind_anchor_id = message_id
        if dropped > 0:
            self._rewind_dropped_tool_calls = bool(self._rewind_dropped_tool_calls or dropped_tc)
        elif self._rewind_dropped_tool_calls is None:
            self._rewind_dropped_tool_calls = False
        # After a deep truncation reaching before the old window, warm a small tail off-loop
        # so immediate event-loop reads (session.last, ends_with_open_reply) never cache-miss.
        if (
            dropped > 0
            and isinstance(self.messages, MessageList)
            and self.messages.is_windowed
            and self.messages.loaded_window_len == 0
            and len(self.messages) > 0
            and not _is_on_running_event_loop()
        ):
            self.messages.expand_window_to(max(0, len(self.messages) - 16))
        return dropped

    @override
    def last_user_turn_index(self) -> Optional[int]:
        ml = self._windowed_ml()
        if ml is None:
            return super().last_user_turn_index()
        for i in range(len(ml) - 1, ml.window_start - 1, -1):
            if self.is_user_turn(ml.raw_at(i)):
                return i
        if ml.base_head is not None and self.session_id:
            win_pos = self._storage_index_at_logical(ml.window_start)
            found = message_data.find_last_user_turn_in_db(
                self.session_id,
                before_storage_index=win_pos,
                owner_id=self.owner_id,
            )
            if found is not None and 0 <= found[0] < ml.window_start:
                return found[0]
        return None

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
    def find_tool_call(self, tool_call_id: str) -> Optional[Tuple[int, Dict[str, Any]]]:
        if not tool_call_id:
            return None
        ml = self._windowed_ml()
        if ml is None:
            return super().find_tool_call(tool_call_id)
        for i in range(len(ml) - 1, ml.window_start - 1, -1):
            msg = ml[i]
            if self._msg_matches_tool_call_id(msg, tool_call_id):
                return (i, msg)
        for idx in sorted(ml.point_cache_indices, reverse=True):
            msg = ml[idx]
            if self._msg_matches_tool_call_id(msg, tool_call_id):
                return (idx, msg)
        if ml.base_head is not None and self.session_id:
            parent = ml.find_tool_call_message(tool_call_id)
            if parent is not None:
                mid = self.message_id(parent)
                if mid:
                    try:
                        return (self.index_of(mid), parent)
                    except MessageNotFound:
                        pass
        return None

    @staticmethod
    def _msg_matches_tool_call_id(message: Dict[str, Any], tool_call_id: str) -> bool:
        if message.get("role") != "assistant":
            return False
        tcs = message.get("tool_calls")
        if isinstance(tcs, list):
            for tc in cast(List[Any], tcs):
                if isinstance(tc, dict) and cast(Dict[str, Any], tc).get("id") == tool_call_id:
                    return True
        metadata: Dict[str, Any] = message.get("metadata") or {}
        ids = metadata.get("protected_tool_call_ids")
        if message.get("tool_calls_ciphertext") and isinstance(ids, list) and tool_call_id in ids:
            return True
        return False

    @override
    def has_tool_call(self, tool_call_id: str) -> bool:
        if not tool_call_id:
            return False
        ml = self._windowed_ml()
        if ml is None:
            if super().has_tool_call(tool_call_id):
                return True
            for i in range(len(self.messages) - 1, -1, -1):
                message = self.messages[i]
                metadata: Dict[str, Any] = message.get("metadata") or {}
                ids = metadata.get("protected_tool_call_ids")
                if (
                    message.get("tool_calls_ciphertext")
                    and isinstance(ids, list)
                    and tool_call_id in ids
                ):
                    return True
            return False
        return self.find_tool_call(tool_call_id) is not None

    @override
    def has_tool_result(self, tool_call_id: str) -> bool:
        if not tool_call_id:
            return False
        ml = self._windowed_ml()
        if ml is None:
            return super().has_tool_result(tool_call_id)
        for i in range(len(ml) - 1, ml.window_start - 1, -1):
            m = ml.raw_at(i)
            if m.get("role") == "tool" and m.get("tool_call_id") == tool_call_id:
                return True
        for idx in ml.point_cache_indices:
            m = ml.raw_at(idx)
            if m.get("role") == "tool" and m.get("tool_call_id") == tool_call_id:
                return True
        if ml.base_head is not None and self.session_id:
            return message_data.has_tool_result_in_db(
                self.session_id, tool_call_id, owner_id=self.owner_id,
            )
        return False

    @override
    def has_any_tool_activity(self) -> bool:
        if self._cached_has_tool_activity is not None:
            return self._cached_has_tool_activity
        ml = self._windowed_ml()
        if ml is None:
            found = super().has_any_tool_activity()
            if found:
                self._cached_has_tool_activity = True
            return found
        for i in range(len(ml) - 1, ml.window_start - 1, -1):
            m = ml.raw_at(i)
            if m.get("role") == "tool" or m.get("tool_calls") or m.get("tool_calls_ciphertext"):
                self._cached_has_tool_activity = True
                return True
        for idx in ml.point_cache_indices:
            m = ml.raw_at(idx)
            if m.get("role") == "tool" or m.get("tool_calls") or m.get("tool_calls_ciphertext"):
                self._cached_has_tool_activity = True
                return True
        if ml.base_head is not None and self.session_id:
            found = message_data.has_any_tool_activity_in_db(
                self.session_id, owner_id=self.owner_id,
            )
            self._cached_has_tool_activity = found
            return found
        return False

    def has_protected_history(self) -> bool:
        """Whether any canonical message in this session belongs to a protected agent run."""
        if self._cached_has_protected_history is not None:
            return self._cached_has_protected_history
        ml = self._windowed_ml()
        if ml is None:
            found = any(message_scope(m) is not None for m in self.messages)
            self._cached_has_protected_history = found
            return found
        for i in range(len(ml) - 1, ml.window_start - 1, -1):
            if message_scope(ml.raw_at(i)) is not None:
                self._cached_has_protected_history = True
                return True
        for idx in ml.point_cache_indices:
            if message_scope(ml.raw_at(idx)) is not None:
                self._cached_has_protected_history = True
                return True
        if ml.base_head is not None and self.session_id:
            found = message_data.has_protected_history_in_db(
                self.session_id, owner_id=self.owner_id,
            )
            self._cached_has_protected_history = found
            return found
        return False

    def replay_opened_tool_packages(self) -> List[str]:
        """Replay open/close tool-package calls across canonical history without loading all N."""
        from agent.tools.ref_auto_open import filter_failed_package_action_messages
        ml = self._windowed_ml()
        if ml is None or ml.base_head is None or not self.session_id:
            return self.opened_packages_from_history(
                filter_failed_package_action_messages(self.messages)
            )
        tail_cut = min(len(ml), ml.delta().tail_cut)
        max_pos: Optional[int] = None
        if tail_cut > 0:
            win_boundary = min(tail_cut, ml.window_start)
            if win_boundary > 0:
                slot = message_data.canonical_slot_at_logical_index(
                    self.session_id,
                    win_boundary - 1,
                    owner_id=self.owner_id,
                    canonical_count=ml.base_head.canonical_count,
                )
                max_pos = slot[1] if slot is not None else None
        prefix_candidates: List[Dict[str, Any]] = []
        if max_pos is not None:
            kconv = get_active_kconv()
            encrypted = bool(self.meta.get("encrypted"))
            raw_rows = message_data.load_package_action_messages(
                self.session_id, max_storage_index=max_pos, owner_id=self.owner_id,
            )
            prefix_candidates = [
                hybrid_store.prepare_loaded_message(r, encrypted=encrypted, kconv=kconv)
                for r in raw_rows
            ]
        tail_candidates = [
            ml.raw_at(i)
            for i in range(ml.window_start, len(ml))
            if (ml.raw_at(i).get("role") == "assistant" and ml.raw_at(i).get("tool_calls"))
            or ml.raw_at(i).get("role") == "tool"
        ]
        return self.opened_packages_from_history(
            filter_failed_package_action_messages(prefix_candidates + tail_candidates)
        )

    @override
    def is_user_turn(self, message: Dict[str, Any]) -> bool:
        """「独立用户回合」的产品口径——必须与前端 after_user_index 计数一致，
        否则 rewind_to_user_turn / 截断 consent 守卫会误判「非最新」（凭空弹确认）。"""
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
        ml = self._windowed_ml()
        if ml is not None and ml.base_head is not None and self.session_id:
            # First scan any loaded messages in [window_start, index - 1] in memory.
            for i in range(index - 1, ml.window_start - 1, -1):
                msg = ml.raw_at(i)
                if self.is_user_turn(msg):
                    return self.truncate_after(self.message_id(msg) or "", consent=consent)
                if self._is_task_event(msg) and msg.get("arrival") != "injection":
                    return self.rewind_to_task_event(message_id=self.message_id(msg) or "", consent=consent)
            # Crossed window_start: query SQLite plaintext columns directly (zero N+1 point loads / decrypts).
            before_logical = min(index, ml.window_start)
            if before_logical > 0:
                before_pos = self._storage_index_at_logical(before_logical)
                if before_pos is None:
                    prev_pos = self._storage_index_at_logical(before_logical - 1)
                    before_pos = (prev_pos + 1) if prev_pos is not None else None
                if before_pos is not None:
                    anchor_hit = message_data.find_rewind_anchor_before_in_db(
                        self.session_id,
                        before_storage_index=before_pos,
                        owner_id=self.owner_id,
                    )
                    if anchor_hit is not None:
                        aid, akind = anchor_hit
                        if akind == "user":
                            return self.truncate_after(aid, consent=consent)
                        return self.rewind_to_task_event(message_id=aid, consent=consent)
            raise MessageNotFound("这条回复之前没有可重答的用户消息或后台事件，无法安全定位回合。")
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
        ml = self._windowed_ml()
        if ml is not None and ml.base_head is not None and self.session_id:
            seen: List[str] = []
            seen_set: set[str] = set()
            for mid in message_data.find_task_event_ids_by_task_id(
                self.session_id, wanted, owner_id=self.owner_id,
            ):
                if mid not in seen_set:
                    seen.append(mid)
                    seen_set.add(mid)
            for i in range(ml.window_start, len(ml)):
                m = ml.raw_at(i)
                if self._is_task_event(m) and str(m["task_event"].get("task_id") or "") == wanted:
                    mid = self.message_id(m)
                    if mid and mid not in seen_set:
                        seen.append(mid)
                        seen_set.add(mid)
            if len(seen) > 1:
                raise AmbiguousTaskEvent(
                    "同一任务有多条后台提醒，无法确定要重新处理哪一条；"
                    "请刷新客户端并点击具体提醒，使用消息 ID 重试。"
                )
            return seen[0] if seen else None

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
            self.rewind_anchor_id = anchor
            return 0
        next_id = self.message_id(self.messages[index + 1])
        if not next_id:
            raise MessageNotFound("提醒后的消息缺少消息 ID，无法安全回退，请刷新后重试。")
        dropped = self.truncate_before(next_id, consent=consent)
        self.rewind_anchor_id = anchor
        return dropped

    def rewind_to_latest_turn(self, *, consent: bool = False) -> int:
        """Anchorless regenerate targets the latest independent user or non-injected task event."""
        for msg in reversed(self.messages):
            if self.is_user_turn(msg):
                return self.rewind_to_user_turn(-1, consent=consent)
            if self._is_task_event(msg) and msg.get("arrival") != "injection":
                return self.rewind_to_task_event(message_id=self.message_id(msg) or "", consent=consent)
        raise MessageNotFound("No user message to regenerate from")


__all__ = ["FlopsSession", "AmbiguousTaskEvent"]
