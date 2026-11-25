"""FlopsDatabase —— 框架 ``Database`` 协议的产品实现（Run 统一第 3 步）。

把框架的细粒度会话持久化原语映射到现有存储：

- 读：``database.hybrid_store``（Redis cache-aside + SQLite source-of-truth，
  与生产 chat 装载同一条路径），根 key 上被手术式直写的会话级字段经
  ``merge_root_meta`` 回调并入（权威源只有根 key，见 server.py
  ``_merge_conv_meta_from_redis_meta_key``）。
- 写：``conversation_system.store`` 的细粒度原语（append / truncate / replace /
  patch），每个操作 O(改动条数)，**不退化成全量重写** —— 加密大会话全量重写约 3 秒，
  这正是框架协议拆细的动机。

密钥：框架每个方法透传 ``keys``；本实现认 ``keys["k_conv"]``（32 字节 K_conv），
在方法调用期间临时放进 crypto contextvar，底层加解密与现有路径同源。``keys`` 不带
k_conv 时沿用环境里已设的 contextvar（chat_v2 请求中游走到这里的常态）。
"""
from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Dict, List, Mapping, Optional

from agent.conversation_system.data import hybrid_store

from agent.crypto_system.crypto_context import clear_active_kconv, set_active_kconv
from .store import (
    append_conversation_messages,
    conversation_meta_key,
    create_empty_conversation,
    encrypted_meta_sentinel,
    patch_conversation_root_meta,
    replace_conversation_message,
    truncate_conversation_messages,
)

# 根 key 不该存的字段（与 store._meta_for_persistence / _CONV_DROP 同口径）：
# Session.meta 可能携带整段 context_summaries，patch 回根 meta 前必须剥掉。
_META_DROP = frozenset({"messages", "context_summaries", "storage_layout"})

# 加密对话里需随 K_conv 加密的根 meta string 字段。
_META_ENCRYPT_FIELDS = ["title", "preview"]


@contextmanager
def _key_scope(keys: Optional[Mapping[str, Any]]):
    """keys 里带 k_conv 时临时设进 contextvar，出方法即还原；不带则沿用环境。"""
    token = None
    kconv = keys.get("k_conv") if keys else None
    if isinstance(kconv, (bytes, bytearray)):
        token = set_active_kconv(bytes(kconv))
    try:
        yield
    finally:
        if token is not None:
            clear_active_kconv(token)


class FlopsDatabase:
    """框架 ``flops_agent.seams.database.Database`` 的产品实现。

    Args:
        redis_client: 用户池 redis client（legacy 根 key / message_order 所在）。
        merge_root_meta: ``(conversation_dict, redis, conv_key) -> None`` 回调，
            把根 key 上手术式直写的会话级字段并入读出的 meta（server.py 的
            ``_merge_conv_meta_from_redis_meta_key``）。不传则跳过并入 ——
            仅限根 key 直写字段无关的场合（如单测）。
    """

    def __init__(self, redis_client: Any, *, merge_root_meta: Any = None):
        self._redis = redis_client
        self._merge_root_meta = merge_root_meta

    def _key(self, session_id: str, owner_id: str) -> str:
        if not owner_id:
            raise ValueError("FlopsDatabase requires owner_id (legacy keyspace is per-user)")
        return conversation_meta_key(owner_id, session_id)

    # ── 读 ───────────────────────────────────────────────────────────────────

    def load_meta(
        self, session_id: str, *, owner_id: str = "", keys: Optional[Mapping[str, Any]] = None
    ) -> Optional[Dict[str, Any]]:
        with _key_scope(keys):
            meta = hybrid_store.load_conversation_meta(self._redis, owner_id, session_id)
        if meta is None:
            return None
        if self._merge_root_meta is not None and owner_id:
            self._merge_root_meta(meta, self._redis, self._key(session_id, owner_id))
        return meta

    def load_messages(
        self,
        session_id: str,
        *,
        owner_id: str = "",
        keys: Optional[Mapping[str, Any]] = None,
        start: int = 0,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        with _key_scope(keys):
            merged = hybrid_store.load_merged_conversation(self._redis, owner_id, session_id)
        if not merged:
            return []
        messages: List[Dict[str, Any]] = merged.get("messages") or []
        end = len(messages) if limit is None else start + limit
        return messages[start:end]

    def count_messages(self, session_id: str, *, owner_id: str = "") -> int:
        from agent.conversation_system.data.message import count_canonical_messages
        return count_canonical_messages(session_id, owner_id=owner_id)

    # ── 写 ───────────────────────────────────────────────────────────────────

    def append_messages(
        self,
        session_id: str,
        messages: List[Dict[str, Any]],
        *,
        owner_id: str = "",
        keys: Optional[Mapping[str, Any]] = None,
    ) -> None:
        with _key_scope(keys):
            append_conversation_messages(
                self._redis, self._key(session_id, owner_id), messages
            )

    def synchronize_session(
        self, session: Any, *, keys: Optional[Mapping[str, Any]] = None,
    ) -> int:
        """Reconcile identities under the write lock, never infer intent from count.

        Only unseen task events may be merged automatically. An ordinary concurrent
        writer requires a reload; a snapshot that deliberately removes known rows
        retains the existing regeneration semantics.
        """
        from infra.sqlite import transaction
        from .store import save_merged_conversation
        from .task_events import acknowledge_persisted_task_events

        cid, uid = session.session_id, session.owner_id
        with _key_scope(keys), transaction(immediate=True):
            from .data.message import canonical_message_ids
            stored_ids = canonical_message_ids(cid, owner_id=uid)
            incoming = list(session.messages)
            original_tail = incoming[-1] if incoming else None
            ids = [m.get("_msg_id") for m in incoming]
            incoming_ids = set(ids)
            stored_id_set = set(stored_ids)
            baseline = getattr(session, "persisted_message_ids", None)
            if baseline is None:
                baseline = [mid for mid in stored_ids if mid in incoming_ids]
            else:
                from .data.message import current_successor
                # A direct persist_message may have reissued this session's own
                # tail since its last sync. That is an identity edit, not a rewind.
                baseline = [
                    (current_successor(cid, mid, owner_id=uid) or mid)
                    if mid and mid not in incoming_ids else mid for mid in baseline
                ]
            unseen_ids = stored_id_set - set(baseline) - incoming_ids
            unseen = ([m for m in self.load_messages(cid, owner_id=uid, keys=keys)
                       if m.get("_msg_id") in unseen_ids] if unseen_ids else [])
            if unseen and any(mid not in incoming_ids for mid in baseline if mid):
                raise ValueError("history changed during truncation; reload required")
            for message in unseen:
                if message.get("kind") != "task_event" or not message.get("isMeta"):
                    raise ValueError("concurrent history writer; reload required")
                # Preserve database order, inserting before the run's unpersisted tail.
                pos = stored_ids.index(str(message["_msg_id"]))
                preceding = set(stored_ids[:pos])
                at = max((i + 1 for i, m in enumerate(incoming)
                          if m.get("_msg_id") in preceding), default=0)
                incoming.insert(at, message)
            # Replayed receipts may already be present in the session.
            seen: set[str] = set()
            unique: List[Dict[str, Any]] = []
            for m in incoming:
                mid = str(m.get("_msg_id") or "")
                if mid.startswith("task-event-") and mid in seen:
                    continue
                seen.add(mid)
                unique.append(m)
            incoming = unique
            ids = [m.get("_msg_id") for m in incoming]
            old_count = len(stored_ids)
            if ids[:old_count] == stored_ids and len(incoming) > old_count:
                self.append_messages(cid, incoming[old_count:], owner_id=uid, keys=keys)
            elif ids == stored_ids:
                if original_tail is not None:
                    tail_index = ids.index(original_tail.get("_msg_id"))
                    self.replace_message(cid, tail_index, original_tail, owner_id=uid, keys=keys)
            else:
                # A known identity disappearing from storage is a competing rewind,
                # not permission for this stale run to resurrect its old branch.
                if any(mid and mid not in stored_id_set for mid in baseline if mid in incoming_ids):
                    raise ValueError("session branch changed; reload required")
                meta = self.load_meta(cid, owner_id=uid, keys=keys) or {}
                meta["messages"] = incoming
                save_merged_conversation(self._redis, self._key(cid, uid), meta)
            result = len(incoming) - old_count
        session.messages[:] = incoming
        session.persisted_message_ids = [m.get("_msg_id") for m in incoming]
        # SQLite committed before Redis receipt removal. Failure leaves a replayable
        # queue entry; stable message ids make a retry harmless.
        acknowledge_persisted_task_events(self._redis, uid, cid,
                                          {str(m.get("_msg_id")) for m in incoming})
        return result

    def truncate_messages(
        self, session_id: str, *, keep: int, owner_id: str = ""
    ) -> None:
        truncate_conversation_messages(self._redis, self._key(session_id, owner_id), keep)

    def replace_message(
        self,
        session_id: str,
        index: int,
        message: Dict[str, Any],
        *,
        owner_id: str = "",
        keys: Optional[Mapping[str, Any]] = None,
    ) -> None:
        with _key_scope(keys):
            replace_conversation_message(
                self._redis, self._key(session_id, owner_id), index, message
            )

    def patch_meta(
        self,
        session_id: str,
        fields: Dict[str, Any],
        *,
        owner_id: str = "",
        keys: Optional[Mapping[str, Any]] = None,
    ) -> None:
        fields = {k: v for k, v in fields.items() if k not in _META_DROP}
        # 加密字段回环防护：Session.meta 里的 title 若还是加密哨兵（本轮没改成新明文），
        # 必须从 patch 里剥掉 —— patch_conversation_root_meta 对 patch 到的加密字段会
        # 先丢旧 ciphertext 再按"新明文"重加密，把哨兵当新明文送进去等于销毁 title 密文。
        for f in _META_ENCRYPT_FIELDS:
            if fields.get(f) == encrypted_meta_sentinel(f):
                fields.pop(f, None)
        # 协议约定：值 None = 删除该字段（框架撤运行态标记用），翻译成 remove_fields。
        removes = [k for k, v in fields.items() if v is None]
        fields = {k: v for k, v in fields.items() if v is not None}
        if not fields and not removes:
            return
        with _key_scope(keys):
            patch_conversation_root_meta(
                self._redis,
                self._key(session_id, owner_id),
                patch=fields or None,
                remove_fields=removes or None,
                encrypt_fields=_META_ENCRYPT_FIELDS,
            )

    def create_session(
        self, session_id: str, *, owner_id: str = "", meta: Optional[Dict[str, Any]] = None
    ) -> None:
        key = self._key(session_id, owner_id)
        if self._redis.exists(key):
            return  # 幂等：已存在即不动（协议要求重复调用无副作用）
        create_empty_conversation(self._redis, owner_id, session_id, dict(meta or {}))


__all__ = ["FlopsDatabase"]
