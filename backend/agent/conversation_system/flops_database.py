"""FlopsDatabase —— 框架 ``Database`` 协议的产品实现（Run 统一第 3 步）。

把框架的细粒度会话持久化原语映射到现有存储：

- 读：``database.hybrid_store``（Redis cache-aside + SQLite source-of-truth，
  与生产 chat 装载同一条路径），根 key 上被手术式直写的会话级字段经
  ``merge_root_meta`` 回调并入（权威源只有根 key，见 server.py
  ``_merge_conv_meta_from_redis_meta_key``）。
- 写：``conversation_system.store`` 的细粒度原语（append / truncate / replace /
  splice / patch），基于 ``conversations`` 表内原子维护的 ``HistoryHead``
  （``history_rev`` / ``prefix_epoch`` / ``leaf``）与 ``MessageList`` 增量状态，
  每个操作 O(改动条数)，**绝不退化成全量读写**。

密钥：框架每个方法透传 ``keys``；本实现认 ``keys["k_conv"]``（32 字节 K_conv），
在方法调用期间临时放进 crypto contextvar，底层加解密与现有路径同源。``keys`` 不带
k_conv 时沿用环境里已设的 contextvar（chat_v2 请求中游走到这里的常态）。
"""
from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Set, Tuple, cast

from agent.conversation_system.data import (
    context_policy as context_policy_data,
    hybrid_store,
    message as message_data,
)
from agent.crypto_system.crypto_context import (
    clear_active_kconv,
    get_active_kconv,
    set_active_kconv,
)
from .message_list import MessageList, _TrackedMessage  # pyright: ignore[reportPrivateUsage]
from .store import (
    append_conversation_messages,
    conversation_meta_key,
    create_empty_conversation,
    encrypted_meta_sentinel,
    patch_conversation_root_meta,
    replace_conversation_message,
    splice_conversation_tail,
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


class _SessionIdLookup:
    """Lazy O(1) container for ``acknowledge_persisted_task_events`` without O(N) set builds."""

    __slots__ = ("_messages", "_extra")

    def __init__(self, messages: Sequence[Dict[str, Any]], extra: Set[str] | None = None) -> None:
        self._messages = messages
        self._extra = extra or set()

    def __contains__(self, item: object) -> bool:
        if not isinstance(item, str) or not item:
            return False
        if item in self._extra:
            return True
        if isinstance(self._messages, MessageList):
            return self._messages.contains_id(item)
        return any(m.get("_msg_id") == item for m in self._messages)


def _decrypt_rows_if_needed(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not rows:
        return rows
    kconv = get_active_kconv()
    if kconv is None:
        return rows
    from .message_crypto import ENCRYPTED_FIELDS, decrypt_message_for_use
    out: List[Dict[str, Any]] = []
    for row in rows:
        if any(row.get(ct) for _, ct in ENCRYPTED_FIELDS):
            out.append(decrypt_message_for_use(row, kconv))
        else:
            out.append(row)
    return out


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

    def _conv_is_encrypted(
        self,
        session_id: str,
        owner_id: str,
        *,
        meta: Optional[Mapping[str, Any]] = None,
    ) -> bool:
        if meta is not None and "encrypted" in meta:
            return bool(meta.get("encrypted"))
        conv = hybrid_store.get_conversation(session_id)
        if conv is None:
            return False
        if owner_id and conv.get("user_id") != owner_id:
            return False
        return bool(conv.get("encrypted"))

    @staticmethod
    def _find_tool_call_with_decrypt(
        session_id: str,
        owner_id: str,
        tool_call_id: str,
        *,
        before_storage_index: Optional[int],
        encrypted: bool,
        kconv: Optional[bytes],
    ) -> Optional[Tuple[int, Dict[str, Any]]]:
        def _matches_tcid(prepared: Dict[str, Any]) -> bool:
            if prepared.get("role") != "assistant":
                return False
            tcs = prepared.get("tool_calls")
            if isinstance(tcs, list):
                for tc in cast(List[Any], tcs):
                    if isinstance(tc, dict) and cast(Dict[str, Any], tc).get("id") == tool_call_id:
                        return True
            meta = prepared.get("metadata")
            ids = cast(Dict[str, Any], meta).get("protected_tool_call_ids") if isinstance(meta, dict) else None
            return bool(prepared.get("tool_calls_ciphertext") and isinstance(ids, list) and tool_call_id in ids)

        # 1. Fast neighborhood probe: in tool protocols, the issuing assistant almost always
        # sits 1..8 rows immediately before the tool result. Avoid full-history LIKE scans!
        near = message_data.canonical_recent_messages(
            session_id,
            limit=12,
            max_storage_index=(before_storage_index - 1) if before_storage_index is not None else None,
            owner_id=owner_id,
        )
        for raw in near:
            if raw.get("role") != "assistant":
                continue
            if not (raw.get("tool_calls") or raw.get("tool_calls_ciphertext")):
                continue
            prepared = hybrid_store.prepare_loaded_message(raw, encrypted=encrypted, kconv=kconv)
            if _matches_tcid(prepared):
                loc = message_data.canonical_logical_index_of_msg_id(
                    session_id, str(raw.get("_msg_id") or ""), owner_id=owner_id,
                )
                return (loc[0] if loc is not None else -1, prepared)

        # 2. Deeper fallback (only when a tool result is >12 rows after its assistant call).
        if not encrypted:
            found = message_data.find_tool_call_message_in_db(
                session_id,
                tool_call_id,
                before_storage_index=before_storage_index,
                owner_id=owner_id,
            )
            if found is not None:
                return (
                    found[0],
                    hybrid_store.prepare_loaded_message(found[1], encrypted=False, kconv=None),
                )
            return None

        if kconv is not None:
            deeper_before = int(near[-1]["_msg_index"]) if near else before_storage_index
            for batch in message_data.iter_encrypted_tool_call_assistants_reverse(
                session_id,
                before_storage_index=deeper_before,
                batch_size=32,
                owner_id=owner_id,
            ):
                for raw in batch:
                    prepared = hybrid_store.prepare_loaded_message(raw, encrypted=True, kconv=kconv)
                    if _matches_tcid(prepared):
                        loc = message_data.canonical_logical_index_of_msg_id(
                            session_id, str(raw.get("_msg_id") or ""), owner_id=owner_id,
                        )
                        return (loc[0] if loc is not None else -1, prepared)
        return None

    def _make_window_loaders(
        self,
        session_id: str,
        owner_id: str,
        *,
        encrypted: bool,
        captured_kconv: Optional[bytes],
    ):
        def _eff_kconv() -> Optional[bytes]:
            return captured_kconv if captured_kconv is not None else get_active_kconv()

        def _slot_loader(logical_index: int) -> Optional[Dict[str, Any]]:
            rows = message_data.load_canonical_range(
                session_id,
                logical_start=logical_index,
                limit=1,
                owner_id=owner_id,
            )
            if not rows:
                return None
            return hybrid_store.prepare_loaded_message(
                rows[0], encrypted=encrypted, kconv=_eff_kconv(),
            )

        def _range_loader(start: int, end: int) -> List[Dict[str, Any]]:
            limit = max(0, int(end) - int(start))
            if limit <= 0:
                return []
            rows = message_data.load_canonical_range(
                session_id,
                logical_start=start,
                limit=limit,
                owner_id=owner_id,
            )
            kc = _eff_kconv()
            return [
                hybrid_store.prepare_loaded_message(r, encrypted=encrypted, kconv=kc)
                for r in rows
            ]

        def _tool_call_finder(tool_call_id: str, before_index: Optional[int]) -> Optional[Dict[str, Any]]:
            before_pos: Optional[int] = None
            if before_index is not None:
                slot = message_data.canonical_slot_at_logical_index(
                    session_id, before_index, owner_id=owner_id,
                )
                if slot is not None:
                    before_pos = slot[1]
            res = self._find_tool_call_with_decrypt(
                session_id,
                owner_id,
                tool_call_id,
                before_storage_index=before_pos,
                encrypted=encrypted,
                kconv=_eff_kconv(),
            )
            return res[1] if res is not None else None

        return _slot_loader, _range_loader, _tool_call_finder

    def open_session_messages(
        self,
        session_id: str,
        *,
        owner_id: str = "",
        keys: Optional[Mapping[str, Any]] = None,
        meta: Optional[Mapping[str, Any]] = None,
    ) -> MessageList:
        """Open a lightweight ``MessageList`` for a ``Session``.

        When the conversation has a v3 identity-verified context projection with
        ``tail_start > 0``, loads ONLY the tool-aligned active tail plus the small
        point set needed by projection/boundary verification (``tail_start - 1``,
        ``reinject_indices``, and their issuing assistant calls). Never materializes
        the summarized prefix.

        When no summary exists yet (or legacy v1/v2 / boundary beyond current count),
        loads canonical messages via explicit bounded SQLite batches without inventing
        an arbitrary last-N cutoff.
        """
        with _key_scope(keys):
            kconv = get_active_kconv()
            encrypted = self._conv_is_encrypted(session_id, owner_id, meta=meta)
            head = message_data.load_head_state(session_id, owner_id=owner_id)
            if head is None:
                # Legacy Redis-only fallback (no SQLite conversation row yet).
                if meta is not None:
                    merged = hybrid_store.load_merged_conversation(self._redis, owner_id, session_id)
                    msgs = list(merged.get("messages") or []) if merged else []
                    return MessageList(msgs, conversation_id=session_id, owner_id=owner_id)
                return MessageList([], conversation_id=session_id, owner_id=owner_id)

            slot_loader, range_loader, tool_call_finder = self._make_window_loaders(
                session_id, owner_id, encrypted=encrypted, captured_kconv=kconv,
            )
            if head.canonical_count == 0:
                return MessageList(
                    [],
                    head=head,
                    conversation_id=session_id,
                    owner_id=owner_id,
                    slot_loader=slot_loader,
                    range_loader=range_loader,
                    tool_call_finder=tool_call_finder,
                )

            proj_state, proj_proof = context_policy_data.load_state_and_proof(owner_id, session_id)
            is_v3 = (
                isinstance(proj_state, dict)
                and proj_state.get("history_digest_version") == 3
            )
            raw_tail_start = (
                int(proj_state.get("tail_start") or 0)
                if (is_v3 and isinstance(proj_state, dict))
                else 0
            )

            # Fast windowed open when a v3 summary boundary covers a non-empty prefix.
            if is_v3 and isinstance(proj_state, dict) and 0 < raw_tail_start <= head.canonical_count:
                for _attempt in range(2):
                    cur_head = head if _attempt == 0 else message_data.load_head_state(session_id, owner_id=owner_id)
                    if cur_head is None or raw_tail_start > cur_head.canonical_count:
                        break
                    total = cur_head.canonical_count
                    window_start = raw_tail_start
                    tail_raw = message_data.load_canonical_range(
                        session_id,
                        logical_start=window_start,
                        canonical_count=total,
                        owner_id=owner_id,
                    )
                    # Tool-protocol align backward so a leading role=tool always has its
                    # issuing assistant inside the loaded window.
                    while window_start > 0 and tail_raw and tail_raw[0].get("role") == "tool":
                        prev_rows = message_data.load_canonical_range(
                            session_id,
                            logical_start=window_start - 1,
                            limit=1,
                            canonical_count=total,
                            owner_id=owner_id,
                        )
                        if not prev_rows:
                            break
                        window_start -= 1
                        tail_raw.insert(0, prev_rows[0])
                        if tail_raw[0].get("role") == "assistant" and (
                            tail_raw[0].get("tool_calls") or tail_raw[0].get("tool_calls_ciphertext")
                        ):
                            break

                    # Pre-fetch boundary predecessor (tail_start - 1) and reinject slots.
                    need_points: Set[int] = set()
                    if raw_tail_start - 1 >= 0 and raw_tail_start - 1 < window_start:
                        need_points.add(raw_tail_start - 1)
                    reinject_raw: Any = proj_state.get("reinject_indices") or []
                    reinject_set: Set[int] = set()
                    if isinstance(reinject_raw, list):
                        for ri in cast(List[Any], reinject_raw):
                            if isinstance(ri, int) and 0 <= ri < window_start:
                                need_points.add(ri)
                                reinject_set.add(ri)

                    point_raw = message_data.load_canonical_at_logical_indices(
                        session_id,
                        sorted(need_points),
                        canonical_count=total,
                        owner_id=owner_id,
                    )
                    point_prepared: Dict[int, Dict[str, Any]] = {
                        idx: hybrid_store.prepare_loaded_message(row, encrypted=encrypted, kconv=kconv)
                        for idx, row in point_raw.items()
                    }
                    # Also pre-fetch issuing assistant calls for reinjected tool results so
                    # projection on the asyncio event loop never incurs a cache miss.
                    for ri in sorted(reinject_set):
                        raw_tool = point_raw.get(ri)
                        prep_tool = point_prepared.get(ri)
                        if raw_tool is None or prep_tool is None or prep_tool.get("role") != "tool":
                            continue
                        tcid = prep_tool.get("tool_call_id")
                        if not isinstance(tcid, str) or not tcid:
                            continue
                        found_parent = self._find_tool_call_with_decrypt(
                            session_id,
                            owner_id,
                            tcid,
                            before_storage_index=int(raw_tool["_msg_index"]),
                            encrypted=encrypted,
                            kconv=kconv,
                        )
                        if found_parent is not None:
                            parent_idx, parent_msg = found_parent
                            if 0 <= parent_idx < window_start and parent_idx not in point_prepared:
                                point_prepared[parent_idx] = parent_msg

                    tail_prepared = [
                        hybrid_store.prepare_loaded_message(r, encrypted=encrypted, kconv=kconv)
                        for r in tail_raw
                    ]
                    head_after = message_data.load_head_state(session_id, owner_id=owner_id)
                    if head_after != cur_head:
                        continue

                    # O(1) prefix-epoch authentication when sibling proof matches current head.
                    verified_epoch: Optional[int] = None
                    verified_until = 0
                    if (
                        isinstance(proj_proof, dict)
                        and proj_proof.get("projection_id") == proj_state.get("projection_id")
                        and proj_proof.get("tail_start") == raw_tail_start
                    ):
                        stamped_epoch = proj_proof.get("prefix_epoch")
                        last_id = proj_proof.get("last_id")
                        last_pos = proj_proof.get("last_storage_index")
                        if (
                            isinstance(stamped_epoch, int)
                            and not isinstance(stamped_epoch, bool)
                            and isinstance(last_id, str)
                            and last_id
                            and isinstance(last_pos, int)
                            and not isinstance(last_pos, bool)
                            and message_data.is_prefix_intact_since(
                                session_id,
                                from_prefix_epoch=min(stamped_epoch, cur_head.prefix_epoch),
                                to_prefix_epoch=max(stamped_epoch, cur_head.prefix_epoch),
                                last_storage_index=last_pos,
                            )
                        ):
                            actual_pos = message_data.canonical_message_slot(
                                session_id, last_id, owner_id=owner_id,
                            )
                            if actual_pos == last_pos:
                                verified_epoch = cur_head.prefix_epoch
                                verified_until = raw_tail_start

                    return MessageList(
                        tail_prepared,
                        head=cur_head,
                        conversation_id=session_id,
                        owner_id=owner_id,
                        window_start=window_start,
                        point_cache=point_prepared,
                        slot_loader=slot_loader,
                        range_loader=range_loader,
                        tool_call_finder=tool_call_finder,
                        verified_prefix_epoch=verified_epoch,
                        verified_prefix_until=verified_until,
                    )

            # Explicit batched cold load (unsummarized / legacy v1-v2 / boundary invalidated).
            head_before = message_data.load_head_state(session_id, owner_id=owner_id)
            all_prepared: List[Dict[str, Any]] = []
            for batch in message_data.iter_canonical_message_batches(
                session_id, start=0, batch_size=500, owner_id=owner_id,
            ):
                for row in batch:
                    all_prepared.append(
                        hybrid_store.prepare_loaded_message(row, encrypted=encrypted, kconv=kconv)
                    )
            head_after = message_data.load_head_state(session_id, owner_id=owner_id)
            matched_head = self._match_snapshot_head(all_prepared, head_before, head_after)
            return MessageList(
                all_prepared,
                head=matched_head,
                conversation_id=session_id,
                owner_id=owner_id,
                window_start=0,
                slot_loader=slot_loader,
                range_loader=range_loader,
                tool_call_finder=tool_call_finder,
            )

    def load_tail(
        self,
        session_id: str,
        limit: int,
        *,
        owner_id: str = "",
        keys: Optional[Mapping[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        """Load only the newest ``limit`` canonical messages in ascending order."""
        n = max(0, int(limit))
        if n == 0:
            return []
        with _key_scope(keys):
            kconv = get_active_kconv()
            encrypted = self._conv_is_encrypted(session_id, owner_id)
            rows = message_data.load_canonical_tail(session_id, n, owner_id=owner_id)
            return [
                hybrid_store.prepare_loaded_message(r, encrypted=encrypted, kconv=kconv)
                for r in rows
            ]

    def load_message(
        self,
        session_id: str,
        message_id: str,
        *,
        owner_id: str = "",
        keys: Optional[Mapping[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Point-load one canonical message by ``_msg_id`` via SQLite PK."""
        if not message_id:
            return None
        with _key_scope(keys):
            row = message_data.get_message(session_id, message_id)
            if row is None:
                return None
            row_uid = str(row.get("user_id") or "")
            if owner_id and row_uid != owner_id:
                return None
            if message_data.message_canonical_state(
                session_id, message_id, owner_id=owner_id or row_uid,
            ) is not True:
                return None
            kconv = get_active_kconv()
            encrypted = self._conv_is_encrypted(session_id, owner_id)
            return hybrid_store.prepare_loaded_message(row, encrypted=encrypted, kconv=kconv)

    def iter_messages(
        self,
        session_id: str,
        *,
        owner_id: str = "",
        keys: Optional[Mapping[str, Any]] = None,
        start: int = 0,
        end: Optional[int] = None,
        batch_size: int = 500,
    ) -> Iterator[List[Dict[str, Any]]]:
        """Explicit batched cold traversal over canonical messages in ``[start, end)``."""
        with _key_scope(keys):
            kconv = get_active_kconv()
            encrypted = self._conv_is_encrypted(session_id, owner_id)
            for batch in message_data.iter_canonical_message_batches(
                session_id,
                start=start,
                end=end,
                batch_size=batch_size,
                owner_id=owner_id,
            ):
                yield [
                    hybrid_store.prepare_loaded_message(r, encrypted=encrypted, kconv=kconv)
                    for r in batch
                ]

    def load_messages(
        self,
        session_id: str,
        *,
        owner_id: str = "",
        keys: Optional[Mapping[str, Any]] = None,
        start: int = 0,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Load canonical messages. Bounded ranges push ``start``/``limit`` into SQL.

        Prefer ``open_session_messages`` for runtime session opening, ``load_tail`` /
        ``load_message`` for point reads, and ``iter_messages`` for explicit cold scans.
        """
        if start > 0 or limit is not None:
            with _key_scope(keys):
                kconv = get_active_kconv()
                encrypted = self._conv_is_encrypted(session_id, owner_id)
                rows = message_data.load_canonical_range(
                    session_id,
                    logical_start=start,
                    limit=limit,
                    owner_id=owner_id,
                )
                return [
                    hybrid_store.prepare_loaded_message(r, encrypted=encrypted, kconv=kconv)
                    for r in rows
                ]
        head_before = message_data.load_head_state(session_id, owner_id=owner_id)
        if head_before is None:
            with _key_scope(keys):
                merged = hybrid_store.load_merged_conversation(self._redis, owner_id, session_id)
            if not merged:
                return []
            return list(merged.get("messages") or [])
        with _key_scope(keys):
            kconv = get_active_kconv()
            encrypted = self._conv_is_encrypted(session_id, owner_id)
            messages: List[Dict[str, Any]] = []
            for batch in message_data.iter_canonical_message_batches(
                session_id, start=0, batch_size=500, owner_id=owner_id,
            ):
                for row in batch:
                    messages.append(
                        hybrid_store.prepare_loaded_message(row, encrypted=encrypted, kconv=kconv)
                    )
        return messages

    @staticmethod
    def _match_snapshot_head(
        messages: List[Dict[str, Any]],
        head_before: Optional[message_data.HistoryHead],
        head_after: Optional[message_data.HistoryHead],
    ) -> Optional[message_data.HistoryHead]:
        n = len(messages)
        last_id = str(messages[-1].get("_msg_id") or "") if n > 0 else None
        for candidate in (head_after, head_before):
            if candidate is None:
                continue
            if candidate.canonical_count != n:
                continue
            if n == 0 or candidate.leaf_msg_id == last_id:
                return candidate
        return None

    def count_messages(self, session_id: str, *, owner_id: str = "") -> int:
        head = message_data.load_head_state(session_id, owner_id=owner_id)
        if head is not None:
            return head.canonical_count
        return message_data.count_canonical_messages(session_id, owner_id=owner_id)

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
        """Reconcile identities under the write lock in O(k), never scanning or rewriting the prefix.

        Only unseen task events may be merged automatically. An ordinary concurrent
        writer or competing branch rewind raises immediately without reading or
        rewriting full history.
        """
        from infra.sqlite import transaction
        from .task_events import acknowledge_persisted_task_events

        cid, uid = session.session_id, session.owner_id
        conv_key = self._key(cid, uid)
        raw_messages = session.messages
        bound_ml: Optional[MessageList] = (
            raw_messages
            if (isinstance(raw_messages, MessageList) and raw_messages.is_bound_to(cid, uid))
            else None
        )

        with _key_scope(keys), transaction(immediate=True) as conn:
            db_head = message_data.load_head_state(cid, owner_id=uid, connection=conn)
            if db_head is None:
                db_head = message_data.HistoryHead(0, 0, 0, None, -1)

            if bound_ml is not None:
                new_head, result, insert_at, inserted_unseen, drop_indices = self._sync_bound_locked(
                    conn, cid, uid, conv_key, bound_ml, db_head,
                )
                plain_replacement: Optional[List[Dict[str, Any]]] = None
            else:
                new_head, result, plain_replacement = self._sync_unbound_locked(
                    conn, cid, uid, conv_key, session, db_head,
                )
                insert_at, inserted_unseen, drop_indices = None, [], []

        # SQLite COMMIT has succeeded — now advance local session state.
        if bound_ml is not None:
            bound_ml.commit_sync(
                new_head,
                insert_at=insert_at,
                inserted_unseen=inserted_unseen,
                drop_indices=drop_indices,
            )
            session._history_head = new_head  # pyright: ignore[reportPrivateUsage]
        else:
            if plain_replacement is not None:
                if isinstance(session.messages, MessageList):
                    session.messages[:] = plain_replacement
                    session.messages.bind_context(cid, uid)
                    session.messages.commit_sync(new_head)
                else:
                    session.messages[:] = plain_replacement
            elif isinstance(session.messages, MessageList):
                session.messages.bind_context(cid, uid)
                session.messages.commit_sync(new_head)
            session._history_head = new_head  # pyright: ignore[reportPrivateUsage]
            if hasattr(session, "persisted_message_ids") and isinstance(session.messages, MessageList):
                session.persisted_message_ids = None

        # SQLite committed before Redis receipt removal. Failure leaves a replayable
        # queue entry; stable message ids make a retry harmless.
        acknowledge_persisted_task_events(
            self._redis, uid, cid, _SessionIdLookup(session.messages),
        )
        return result

    def _sync_bound_locked(
        self,
        conn: Any,
        cid: str,
        uid: str,
        conv_key: str,
        ml: MessageList,
        db_head: message_data.HistoryHead,
    ) -> Tuple[message_data.HistoryHead, int, Optional[int], List[Dict[str, Any]], List[int]]:
        """O(k) transactional reconciliation for a bound ``MessageList``."""
        base = ml.base_head
        assert base is not None
        delta = ml.delta()
        old_count = db_head.canonical_count
        staged_tail: List[Dict[str, Any]] = [
            ml.raw_at(i) for i in range(delta.tail_cut, len(ml))
        ]
        overlay_edits: List[Tuple[int, Dict[str, Any]]] = [
            (i, ml.raw_at(i)) for i in delta.overlay_indices
        ]

        # Fast path: no concurrent writer since this session's base head.
        if db_head.history_rev == base.history_rev:
            clean_tail, drop_indices = self._dedup_staged_tail(
                conn, cid, uid, ml, delta.tail_cut, delta.is_truncation, staged_tail,
            )
            new_head = self._apply_aligned_write(
                conv_key, db_head, ml, delta.tail_cut, delta.is_truncation,
                overlay_edits, clean_tail,
            )
            return new_head, new_head.canonical_count - old_count, None, [], drop_indices

        # Concurrent writer path: verify prefix_epoch before inspecting unseen tail.
        if db_head.prefix_epoch != base.prefix_epoch:
            self._verify_prefix_epoch_change(conn, cid, uid, ml, base, delta.is_truncation)

        # Prefix up through base.leaf_storage_index is intact; read ONLY rows appended after it.
        unseen_raw = message_data.canonical_tail_after(
            cid, after_storage_index=base.leaf_storage_index, owner_id=uid, connection=conn,
        )
        unseen = _decrypt_rows_if_needed(unseen_raw)

        staged_id_set: Set[str] = {
            str(m.get("_msg_id") or "") for m in staged_tail if m.get("_msg_id")
        }
        truly_unseen: List[Dict[str, Any]] = []
        already_in_staged: List[Dict[str, Any]] = []
        for u in unseen:
            umid = str(u.get("_msg_id") or "")
            if umid and umid in staged_id_set:
                already_in_staged.append(u)
                continue
            if delta.is_truncation:
                raise ValueError("history changed during truncation; reload required")
            if u.get("kind") != "task_event" or not u.get("isMeta"):
                raise ValueError("concurrent history writer; reload required")
            truly_unseen.append(u)

        if delta.is_truncation and unseen:
            raise ValueError("history changed during truncation; reload required")

        # Validate any non-task-event unseen rows that appeared in staged_tail (only legal if
        # they are an exact idempotent replay of the leading prefix of staged_tail).
        already_ids: Set[str] = set()
        if already_in_staged:
            non_te = [u for u in already_in_staged if u.get("kind") != "task_event" or not u.get("isMeta")]
            if non_te:
                if len(staged_tail) < len(already_in_staged) or any(
                    str(staged_tail[i].get("_msg_id") or "") != str(already_in_staged[i].get("_msg_id") or "")
                    for i in range(len(already_in_staged))
                ):
                    raise ValueError("concurrent history writer; reload required")
            already_ids = {str(u.get("_msg_id") or "") for u in already_in_staged}

        # Filter staged_tail: skip already-committed ids and duplicate task-event-* entries.
        clean_tail: List[Dict[str, Any]] = []
        drop_indices: List[int] = []
        seen_te: Set[str] = {
            str(u.get("_msg_id") or "")
            for u in truly_unseen
            if str(u.get("_msg_id") or "").startswith("task-event-")
        }
        for offset, m in enumerate(staged_tail):
            mid = str(m.get("_msg_id") or "")
            if mid and mid in already_ids:
                if mid.startswith("task-event-"):
                    # Keep the database copy (already persisted before our tail).
                    drop_indices.append(delta.tail_cut + offset)
                continue
            if mid.startswith("task-event-"):
                if mid in seen_te or message_data.get_message(cid, mid) is not None:
                    drop_indices.append(delta.tail_cut + offset)
                    continue
                seen_te.add(mid)
            clean_tail.append(m)

        # Apply our prefix overlay edits (at their exact pre-unseen indices) and append clean_tail.
        cur_head = db_head
        for edit_idx, edit_msg in overlay_edits:
            cur_head = (
                replace_conversation_message(self._redis, conv_key, edit_idx, edit_msg, head=cur_head)
                or cur_head
            )
        if clean_tail:
            cur_head = (
                append_conversation_messages(self._redis, conv_key, clean_tail, head=cur_head)
                or cur_head
            )

        # Include any already-persisted task_event that was dropped from staged_tail so its
        # database order before our unpersisted tail is preserved in memory.
        to_insert = [
            u for u in unseen
            if (u in truly_unseen) or (
                str(u.get("_msg_id") or "").startswith("task-event-")
                and str(u.get("_msg_id") or "") in already_ids
            )
        ]
        insert_at = base.canonical_count if to_insert else None
        return cur_head, cur_head.canonical_count - old_count, insert_at, to_insert, drop_indices

    @staticmethod
    def _verify_prefix_epoch_change(
        conn: Any,
        cid: str,
        uid: str,
        ml: MessageList,
        base: message_data.HistoryHead,
        is_truncation: bool,
    ) -> None:
        """Distinguish a self-reissue of this session's leaf from a competing rewind/writer."""
        if base.leaf_msg_id is None:
            raise ValueError("concurrent history writer; reload required")
        state = message_data.message_canonical_state(cid, base.leaf_msg_id, owner_id=uid)
        if state is True:
            if is_truncation:
                raise ValueError("history changed during truncation; reload required")
            raise ValueError("concurrent history writer; reload required")
        succ = message_data.current_successor(cid, base.leaf_msg_id, owner_id=uid)
        if succ is None:
            if is_truncation:
                raise ValueError("history changed during truncation; reload required")
            raise ValueError("session branch changed; reload required")
        # Only benign if this session already holds the reissued id at its base leaf slot.
        leaf_idx = base.canonical_count - 1
        if not (0 <= leaf_idx < len(ml) and str(ml.raw_at(leaf_idx).get("_msg_id") or "") == succ):
            raise ValueError("concurrent history writer; reload required")

    @staticmethod
    def _dedup_staged_tail(
        conn: Any,
        cid: str,
        uid: str,
        ml: MessageList,
        tail_cut: int,
        is_truncation: bool,
        staged_tail: List[Dict[str, Any]],
    ) -> Tuple[List[Dict[str, Any]], List[int]]:
        """Deduplicate ``task-event-*`` entries in ``staged_tail`` via O(1) SQLite PK lookups."""
        if not staged_tail:
            return [], []
        anchor_pos: Optional[int] = None
        if is_truncation and tail_cut > 0:
            anchor_id = str(ml.raw_at(tail_cut - 1).get("_msg_id") or "")
            if anchor_id:
                anchor_pos = message_data.canonical_message_slot(
                    cid, anchor_id, owner_id=uid, connection=conn,
                )
        clean: List[Dict[str, Any]] = []
        drop_indices: List[int] = []
        seen_te: Set[str] = set()
        for offset, m in enumerate(staged_tail):
            mid = str(m.get("_msg_id") or "")
            if mid.startswith("task-event-"):
                if mid in seen_te:
                    drop_indices.append(tail_cut + offset)
                    continue
                if not is_truncation:
                    if message_data.get_message(cid, mid) is not None:
                        drop_indices.append(tail_cut + offset)
                        continue
                else:
                    slot = message_data.canonical_message_slot(
                        cid, mid, owner_id=uid, connection=conn,
                    )
                    if slot is not None and (anchor_pos is not None and slot <= anchor_pos):
                        drop_indices.append(tail_cut + offset)
                        continue
                seen_te.add(mid)
            clean.append(m)
        return clean, drop_indices

    def _apply_aligned_write(
        self,
        conv_key: str,
        db_head: message_data.HistoryHead,
        ml: MessageList,
        tail_cut: int,
        is_truncation: bool,
        overlay_edits: List[Tuple[int, Dict[str, Any]]],
        clean_tail: List[Dict[str, Any]],
    ) -> message_data.HistoryHead:
        if not is_truncation and not overlay_edits and not clean_tail:
            return db_head
        if not is_truncation and not overlay_edits and clean_tail:
            return append_conversation_messages(
                self._redis, conv_key, clean_tail, head=db_head,
            ) or db_head
        if not is_truncation and overlay_edits and not clean_tail:
            cur = db_head
            for edit_idx, edit_msg in overlay_edits:
                cur = replace_conversation_message(
                    self._redis, conv_key, edit_idx, edit_msg, head=cur,
                ) or cur
            return cur
        if is_truncation and not overlay_edits and not clean_tail:
            return truncate_conversation_messages(
                self._redis, conv_key, tail_cut, head=db_head,
            ) or db_head
        anchor_msg_id = (
            str(ml.raw_at(tail_cut - 1).get("_msg_id") or "")
            if tail_cut > 0 else None
        )
        return splice_conversation_tail(
            self._redis,
            conv_key,
            cut_logical_index=tail_cut,
            new_tail=clean_tail,
            overlay_edits=overlay_edits,
            anchor_msg_id=anchor_msg_id or None,
            head=db_head,
        ) or db_head

    def _sync_unbound_locked(
        self,
        conn: Any,
        cid: str,
        uid: str,
        conv_key: str,
        session: Any,
        db_head: message_data.HistoryHead,
    ) -> Tuple[message_data.HistoryHead, int, Optional[List[Dict[str, Any]]]]:
        """Compatibility path for plain ``list`` or unbound ``MessageList`` sessions.

        Uses ``HistoryHead``, PK lookups, and ``splice_conversation_tail`` — never calls
        ``load_messages`` or ``save_merged_conversation``.
        """
        raw_messages = session.messages
        incoming: List[Dict[str, Any]] = list(raw_messages)
        overlay_indices: Optional[Tuple[int, ...]] = (
            raw_messages.delta().overlay_indices
            if isinstance(raw_messages, MessageList)
            else None
        )
        prev_head: Optional[message_data.HistoryHead] = getattr(session, "_history_head", None)

        # Fast path when session has a matching prior _history_head (e.g. ``session.messages = session.messages[:1]``).
        if prev_head is not None and prev_head.history_rev == db_head.history_rev:
            return self._sync_plain_aligned(
                conn, cid, uid, conv_key, incoming, db_head, overlay_indices=overlay_indices,
            )

        # Resolve baseline ids (from FlopsSession unbound init, if present).
        raw_baseline: Optional[Sequence[Optional[str]]] = getattr(session, "persisted_message_ids", None)
        incoming_id_set: Set[str] = {
            str(m.get("_msg_id") or "") for m in incoming if m.get("_msg_id")
        }
        baseline_known_ids: Set[str] = set()
        anchor_pos = -1
        dropped_baseline = False
        if raw_baseline is not None:
            for mid in raw_baseline:
                if not mid:
                    continue
                eff = mid
                if mid not in incoming_id_set:
                    succ = message_data.current_successor(cid, mid, owner_id=uid)
                    if succ is not None:
                        eff = succ
                baseline_known_ids.add(eff)
                slot = message_data.canonical_message_slot(cid, eff, owner_id=uid, connection=conn)
                if eff not in incoming_id_set:
                    dropped_baseline = True
                elif slot is None:
                    raise ValueError("session branch changed; reload required")
                if slot is not None and slot > anchor_pos:
                    anchor_pos = slot
        elif prev_head is not None:
            # Plain list whose session was synced previously, and db_head moved concurrently.
            if prev_head.prefix_epoch != db_head.prefix_epoch:
                raise ValueError("session branch changed; reload required")
            anchor_pos = prev_head.leaf_storage_index
            if prev_head.leaf_msg_id and prev_head.leaf_msg_id not in incoming_id_set:
                dropped_baseline = True
        else:
            # Plain Session with no prior sync or baseline: align against DB head directly.
            return self._sync_plain_aligned(
                conn, cid, uid, conv_key, incoming, db_head, overlay_indices=overlay_indices,
            )

        # Check unseen tail rows appended strictly after anchor_pos.
        unseen_raw = message_data.canonical_tail_after(
            cid, after_storage_index=anchor_pos, owner_id=uid, connection=conn,
        )
        unseen = _decrypt_rows_if_needed(unseen_raw)
        truly_unseen: List[Dict[str, Any]] = []
        for u in unseen:
            umid = str(u.get("_msg_id") or "")
            if umid and (umid in incoming_id_set or umid in baseline_known_ids):
                continue
            if dropped_baseline:
                raise ValueError("history changed during truncation; reload required")
            if u.get("kind") != "task_event" or not u.get("isMeta"):
                raise ValueError("concurrent history writer; reload required")
            truly_unseen.append(u)

        pre_unseen_tail_index: Optional[int] = None
        if truly_unseen:
            # Insert unseen task_events after the last persisted message present in incoming.
            insert_pos = 0
            for idx, m in enumerate(incoming):
                mid = str(m.get("_msg_id") or "")
                if mid:
                    slot = message_data.canonical_message_slot(cid, mid, owner_id=uid, connection=conn)
                    if slot is not None and slot <= anchor_pos:
                        insert_pos = idx + 1
            incoming[insert_pos:insert_pos] = truly_unseen
            if overlay_indices is not None:
                shift = len(truly_unseen)
                overlay_indices = tuple(
                    i + shift if i >= insert_pos else i for i in overlay_indices
                )
            elif insert_pos > 0:
                pre_unseen_tail_index = insert_pos - 1

        return self._sync_plain_aligned(
            conn,
            cid,
            uid,
            conv_key,
            incoming,
            db_head,
            overlay_indices=overlay_indices,
            pre_unseen_tail_index=pre_unseen_tail_index,
        )

    def _sync_plain_aligned(
        self,
        conn: Any,
        cid: str,
        uid: str,
        conv_key: str,
        incoming: List[Dict[str, Any]],
        db_head: message_data.HistoryHead,
        *,
        overlay_indices: Optional[Tuple[int, ...]] = None,
        pre_unseen_tail_index: Optional[int] = None,
    ) -> Tuple[message_data.HistoryHead, int, List[Dict[str, Any]]]:
        """Reconcile a plain ``incoming`` list against ``db_head`` using only O(k) store primitives."""
        old_count = db_head.canonical_count
        # Deduplicate task-event-* in incoming while preserving first occurrence.
        seen_te: Set[str] = set()
        unique: List[Dict[str, Any]] = []
        for m in incoming:
            mid = str(m.get("_msg_id") or "")
            if mid.startswith("task-event-"):
                if mid in seen_te:
                    continue
                seen_te.add(mid)
            unique.append(m)
        incoming = unique

        def _apply_overlays(
            head: message_data.HistoryHead, upper: int,
        ) -> message_data.HistoryHead:
            cur = head
            applied: Set[int] = set()
            if overlay_indices:
                for idx in overlay_indices:
                    if 0 <= idx < upper and idx < len(incoming):
                        cur = replace_conversation_message(
                            self._redis, conv_key, idx, incoming[idx], head=cur,
                        ) or cur
                        applied.add(idx)
            if (
                pre_unseen_tail_index is not None
                and 0 <= pre_unseen_tail_index < upper
                and pre_unseen_tail_index < len(incoming)
                and pre_unseen_tail_index not in applied
            ):
                cur = replace_conversation_message(
                    self._redis,
                    conv_key,
                    pre_unseen_tail_index,
                    incoming[pre_unseen_tail_index],
                    head=cur,
                ) or cur
            return cur

        # Fast check 1: pure append (most common plain-list case).
        if len(incoming) > old_count and (
            old_count == 0 or str(incoming[old_count - 1].get("_msg_id") or "") == (db_head.leaf_msg_id or "")
        ):
            cur_head = _apply_overlays(db_head, old_count)
            new_head = append_conversation_messages(
                self._redis, conv_key, incoming[old_count:], head=cur_head,
            ) or cur_head
            return new_head, new_head.canonical_count - old_count, incoming

        # Fast check 2: equal-length with matching leaf -> apply dirty overlays / replace tail.
        if len(incoming) == old_count and old_count > 0 and (
            str(incoming[-1].get("_msg_id") or "") == (db_head.leaf_msg_id or "")
        ):
            cur_head = _apply_overlays(db_head, old_count - 1)
            leaf_idx = old_count - 1
            if (
                overlay_indices is None
                or not overlay_indices
                or leaf_idx in overlay_indices
            ):
                cur_head = replace_conversation_message(
                    self._redis, conv_key, leaf_idx, incoming[leaf_idx], head=cur_head,
                ) or cur_head
            return cur_head, 0, incoming

        # Fast check 3: pure truncation (keep prefix matching canonical slot at len-1).
        if len(incoming) < old_count:
            if len(incoming) == 0:
                new_head = truncate_conversation_messages(
                    self._redis, conv_key, 0, head=db_head,
                ) or db_head
                return new_head, new_head.canonical_count - old_count, incoming
            last_slot = message_data.canonical_slot_at_logical_index(
                cid, len(incoming) - 1, owner_id=uid, canonical_count=old_count, connection=conn,
            )
            if last_slot is not None and str(incoming[-1].get("_msg_id") or "") == last_slot[0]:
                cur_head = _apply_overlays(db_head, len(incoming))
                new_head = truncate_conversation_messages(
                    self._redis, conv_key, len(incoming), head=cur_head,
                ) or cur_head
                return new_head, new_head.canonical_count - old_count, incoming

        # General tail splice: locate maximal matching prefix from tail backward or prefix scan.
        stored_ids = message_data.canonical_message_ids(cid, owner_id=uid)
        cut = 0
        limit = min(len(stored_ids), len(incoming))
        while cut < limit and str(incoming[cut].get("_msg_id") or "") == stored_ids[cut]:
            cut += 1
        cur_head = _apply_overlays(db_head, cut)
        anchor_id = stored_ids[cut - 1] if cut > 0 else None
        new_head = splice_conversation_tail(
            self._redis,
            conv_key,
            cut_logical_index=cut,
            new_tail=incoming[cut:],
            anchor_msg_id=anchor_id,
            head=cur_head,
        ) or cur_head
        return new_head, new_head.canonical_count - old_count, incoming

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
            new_head = replace_conversation_message(
                self._redis, self._key(session_id, owner_id), index, message
            )
        if new_head is not None and isinstance(message, _TrackedMessage):
            owner = message.owner()
            if owner is not None:
                owner.note_external_replace(index, message, new_head)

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
