"""Product-layer persistence adapter connecting :class:`RealtimeSessionBridge`
with Flops's canonical SQLite + Redis ``FlopsDatabase``, authoritative
``context_policy`` compaction loader, encryption boundaries (``K_conv``), and
message identity invariants.

Key invariants enforced
-----------------------
1. **Identity-based atomic positioning (Fix #1)**: NEVER uses cross-transaction
   ``before_count + offset`` index arithmetic. Appended messages are confirmed by
   their own canonical ``_msg_id``; ``replace`` locates the exact target message
   by ``_msg_id`` / ``metadata.realtime.external_id`` AND executes
   ``database.replace_message`` inside ONE SQLite ``BEGIN IMMEDIATE`` transaction,
   strictly refusing to touch ``task-event-*`` or unrelated concurrent inserts.
2. **Cancel-safe strict FIFO serialization (Fix #4)**: Uses a ``threading.Lock``
   plus a chained asyncio background task queue so cancelling a caller (e.g.
   ``downlink_task``) NEVER releases the lock early while a thread is still
   mutating state or SQLite, and ``await applier.drain()`` guarantees every
   enqueued/in-flight write-back commits in exact FIFO order before hangup
   releases mutual exclusion.
3. **Authoritative compaction & ``isMeta`` index alignment (Fix #6)**: Loads
   compaction via ``context_policy_data.load(user_id, conversation_id)``, NEVER
   forwards sealed ``flops:protected-agent-summary:v1:...`` envelopes or
   invalidated summaries, and remaps ``covers_exclusive_end`` from raw-message
   coordinates to filtered ``normalized`` coordinates so ``isMeta`` rows never
   cause post-compaction messages to be dropped.
4. **Sanitized persisted tool arguments (Fix #10)**: Strips server-internal
   ``__``-prefixed keys from ``assistant(tool_calls)`` before writing to storage
   so model-smuggled ``__double_check_approved`` flags are never persisted.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import threading
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Set, Tuple, cast

from flops_agent.realtime import (
    REALTIME_META_KEY,
    RealtimeHistorySeed,
    SessionWriteBackEvent,
    build_realtime_history_seed,
)
from flops_agent.seams.compaction_store import CompactionRecord

from agent.conversation_system.agent_run_crypto import is_protected_run_text
from agent.conversation_system.data import compaction as compaction_data
from agent.conversation_system.data import context_policy as context_policy_data
from agent.conversation_system.data import message as message_data
from agent.realtime_system import data as realtime_data
from agent.tools.internal_args import strip_internal_tool_args

logger = logging.getLogger(__name__)

HistoryChangedNotifier = Callable[[str, str], None]


class RealtimeLeaseLostError(RuntimeError):
    """Raised when the call's cross-process lease has been lost and writes must abort."""


@dataclass(frozen=True)
class LoadedRealtimeHistory:
    """Canonical messages + authoritative compaction loaded for one realtime call."""

    messages: Tuple[Dict[str, Any], ...]
    compaction: Optional[CompactionRecord]
    existing_idempotency_keys: frozenset[str]
    external_id_msg_ids: Dict[str, str]


def _extract_realtime_meta(msg: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    raw_top = msg.get(REALTIME_META_KEY)
    if isinstance(raw_top, dict):
        return dict(cast(Dict[str, Any], raw_top))
    meta = msg.get("metadata")
    if isinstance(meta, dict):
        rt = cast(Dict[str, Any], meta).get(REALTIME_META_KEY)
        if isinstance(rt, dict):
            return dict(cast(Dict[str, Any], rt))
    return None


def _normalize_stored_message_for_seed(msg: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """Convert one Flops stored message into canonical seed form, skipping internal ``isMeta`` rows."""
    if msg.get("isMeta") and msg.get("kind") != "task_event":
        return None
    role = msg.get("role")
    if role not in ("user", "assistant", "tool", "system"):
        return None
    out: Dict[str, Any] = dict(msg)
    rt_meta = _extract_realtime_meta(msg)
    if rt_meta is not None:
        out[REALTIME_META_KEY] = rt_meta
        ext = rt_meta.get("external_id")
        if isinstance(ext, str) and ext:
            out["external_id"] = ext
    if "external_id" not in out:
        mid = msg.get("_msg_id")
        if isinstance(mid, str) and mid:
            out["external_id"] = mid
    return out


def _sanitize_summary_record(record: Optional[CompactionRecord]) -> Optional[CompactionRecord]:
    """Never allow sealed protected-agent summary ciphertext envelopes to leak to upstream models."""
    if record is None:
        return None
    text = (record.summary_text or "").strip()
    if not text:
        return None
    if is_protected_run_text(text):
        logger.warning(
            "realtime omitted sealed protected-agent summary id=%s to prevent ciphertext envelope leak",
            record.id,
        )
        return None
    return record


def load_active_compaction_record(
    user_id: str,
    conversation_id: str,
    meta: Optional[Mapping[str, Any]] = None,
) -> Optional[CompactionRecord]:
    """Load the conversation's authoritative active compaction record.

    - Prefers ``context_policy_data.load(user_id, conversation_id)`` so v3
      ``context_projection_state_v1.active_summary_id``, ``open_summary``, and
      ``InheritedProtectedSummary`` protections are honored.
    - When v3 ``state`` explicitly has ``active_summary_id=None``, returns ``None``
      (never resurrects stale/invalidated rows via ``get_latest_compaction``).
    - Never forwards sealed ``flops:protected-agent-summary:v1:...`` ciphertext
      envelopes as plaintext summaries.
    """
    try:
        state, active = context_policy_data.load(user_id, conversation_id)
        if active is not None:
            return _sanitize_summary_record(active)
        if state is not None:
            # Authoritative v3 state says there is NO active summary.
            return None
    except context_policy_data.InheritedProtectedSummary:
        logger.warning(
            "realtime omitted inherited protected summary conv=%s",
            conversation_id,
        )
        return None
    except PermissionError:
        logger.warning(
            "realtime omitted unauthorized protected summary conv=%s",
            conversation_id,
        )
        return None
    except ValueError:
        # Missing active summary row or legacy meta fallback below
        pass

    # Legacy fallback ONLY when meta explicitly names an active_context_summary_id
    # (never blindly pull an unreferenced row from compactions).
    active_id = ""
    if meta is not None:
        raw_id = meta.get("active_context_summary_id")
        if isinstance(raw_id, str):
            active_id = raw_id.strip()
    if not active_id:
        return None
    row = compaction_data.get_compaction(conversation_id, active_id)
    if row is None:
        return None
    rec = CompactionRecord(
        id=str(row["id"]),
        summary_text=str(row.get("summary_text") or ""),
        covers_exclusive_end=int(row["covers_exclusive_end"]),
        supersedes=row.get("supersedes") if isinstance(row.get("supersedes"), str) else None,
        created_at=float(row.get("created_at") or 0.0),
    )
    return _sanitize_summary_record(rec)


def load_session_history_for_realtime(
    database: Any,
    *,
    user_id: str,
    conversation_id: str,
    keys: Optional[Mapping[str, Any]] = None,
    encrypted: bool = False,
    meta: Optional[Mapping[str, Any]] = None,
) -> LoadedRealtimeHistory:
    """Load decrypted canonical messages + aligned compaction from ``FlopsDatabase``.

    Fail-closed on encrypted conversations: refuses to read without ``k_conv``.
    """
    if encrypted and not (keys and keys.get("k_conv")):
        raise ValueError("Encrypted conversation requires K_conv to load realtime history")

    raw_messages: List[Dict[str, Any]] = database.load_messages(
        conversation_id,
        owner_id=user_id,
        keys=keys,
    )
    if meta is None:
        loaded_meta = database.load_meta(conversation_id, owner_id=user_id, keys=keys)
        meta = cast(Mapping[str, Any], loaded_meta) if isinstance(loaded_meta, Mapping) else None

    compaction = load_active_compaction_record(user_id, conversation_id, meta=meta)

    normalized: List[Dict[str, Any]] = []
    kept_flags: List[bool] = []
    existing_keys: Set[str] = set()
    ext_msg_ids: Dict[str, str] = {}

    for msg in raw_messages:
        msg_id = str(msg.get("_msg_id") or "")
        rt_meta = _extract_realtime_meta(msg)
        if rt_meta is not None:
            idem = rt_meta.get("idempotency_key")
            if isinstance(idem, str) and idem:
                existing_keys.add(idem)
            ext = rt_meta.get("external_id")
            if isinstance(ext, str) and ext and msg_id and not msg_id.startswith("task-event-"):
                ext_msg_ids[ext] = msg_id
        if msg_id and not msg_id.startswith("task-event-"):
            ext_msg_ids.setdefault(msg_id, msg_id)
        norm = _normalize_stored_message_for_seed(msg)
        if norm is not None:
            normalized.append(norm)
            kept_flags.append(True)
        else:
            kept_flags.append(False)

    # Remap compaction.covers_exclusive_end from raw_messages coordinates into
    # filtered `normalized` coordinates so skipped isMeta rows NEVER shift the
    # boundary into dropping real post-compaction messages!
    if compaction is not None:
        raw_end = max(0, min(compaction.covers_exclusive_end, len(raw_messages)))
        adjusted_end = sum(1 for i in range(raw_end) if kept_flags[i])
        compaction = CompactionRecord(
            id=compaction.id,
            summary_text=compaction.summary_text,
            covers_exclusive_end=adjusted_end,
            supersedes=compaction.supersedes,
            created_at=compaction.created_at,
        )

    return LoadedRealtimeHistory(
        messages=tuple(normalized),
        compaction=compaction,
        existing_idempotency_keys=frozenset(existing_keys),
        external_id_msg_ids=ext_msg_ids,
    )


def build_product_realtime_seed(
    loaded: LoadedRealtimeHistory,
    *,
    recent_message_limit: int = 24,
    max_history_chars: int = 24_000,
    include_tool_history: bool = True,
) -> RealtimeHistorySeed:
    """Build a framework :class:`RealtimeHistorySeed` from loaded product history."""
    return build_realtime_history_seed(
        loaded.messages,
        compaction=loaded.compaction,
        recent_message_limit=recent_message_limit,
        max_history_chars=max_history_chars,
        include_tool_history=include_tool_history,
    )


def _sanitize_tool_calls_for_storage(raw_calls: Any) -> Any:
    """Strip server-internal ``__``-prefixed keys from persisted ``assistant.tool_calls``
    so model-smuggled flags (e.g. ``__double_check_approved``) are never echoed into DB."""
    if not isinstance(raw_calls, list):
        return raw_calls
    cleaned_list: List[Any] = []
    for item in cast(List[Any], raw_calls):
        if not isinstance(item, dict):
            cleaned_list.append(item)
            continue
        tc = dict(cast(Dict[str, Any], item))
        fn_raw = tc.get("function")
        if isinstance(fn_raw, dict):
            fn = dict(cast(Dict[str, Any], fn_raw))
            args_raw = fn.get("arguments")
            if isinstance(args_raw, str) and args_raw.strip():
                try:
                    parsed = json.loads(args_raw)
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict):
                    sanitized, stripped = strip_internal_tool_args(cast(Dict[str, Any], parsed))
                    if stripped:
                        fn["arguments"] = json.dumps(sanitized, ensure_ascii=False)
                        tc["function"] = fn
        cleaned_list.append(tc)
    return cleaned_list


def _to_flops_message(
    msg: Mapping[str, Any],
    *,
    call_id: str,
    idempotency_key: str,
    override_msg_id: Optional[str] = None,
    is_replacement: bool = False,
) -> Tuple[Dict[str, Any], Optional[str], str]:
    """Map one framework write-back message to Flops's canonical storage dict.

    Returns ``(flops_msg, external_id, assigned_msg_id)``.
    """
    out: Dict[str, Any] = dict(msg)
    if "tool_calls" in out:
        out["tool_calls"] = _sanitize_tool_calls_for_storage(out["tool_calls"])

    raw_ext = out.pop("external_id", None)
    ext_id = str(raw_ext) if isinstance(raw_ext, str) and raw_ext else None
    raw_rt = out.pop(REALTIME_META_KEY, None)
    rt_meta: Dict[str, Any] = dict(cast(Dict[str, Any], raw_rt)) if isinstance(raw_rt, dict) else {}
    rt_meta.setdefault("call_id", call_id)
    if ext_id:
        rt_meta["external_id"] = ext_id
    if idempotency_key:
        rt_meta["idempotency_key"] = idempotency_key

    raw_meta = out.get("metadata")
    meta: Dict[str, Any] = dict(cast(Dict[str, Any], raw_meta)) if isinstance(raw_meta, dict) else {}
    meta[REALTIME_META_KEY] = rt_meta
    out["metadata"] = meta

    if override_msg_id:
        assigned_id = override_msg_id
    elif ext_id:
        assigned_id = ext_id
    elif isinstance(out.get("_msg_id"), str) and str(out["_msg_id"]).strip():
        assigned_id = str(out["_msg_id"]).strip()
    else:
        assigned_id = f"rt:{call_id}:{uuid.uuid4().hex[:10]}"
    out["_msg_id"] = assigned_id

    if out.get("role") in ("assistant", "tool") and not out.get("run_id"):
        out["run_id"] = f"rtcall:{call_id}"

    if is_replacement:
        out["_content_is_replacement"] = True

    return out, ext_id, assigned_id


class RealtimeSessionWriteBackApplier:
    """Idempotently persists :class:`SessionWriteBackEvent` records into ``FlopsDatabase``.

    Concurrency & cancellation safety
    ---------------------------------
    - Every ``submit(wb)`` appends a task onto a strict FIFO background chain
      (``_tail_task``) AND ``_apply_sync`` runs under a ``threading.Lock``
      (``_sync_lock``).
    - Cancelling a caller awaiting ``apply(wb)`` NEVER releases the lock early
      while a worker thread is still executing ``_apply_sync``, and NEVER drops
      an already-submitted write-back.
    - ``await applier.drain()`` waits for every previously submitted write-back
      to commit cleanly before hangup releases mutual exclusion.
    """

    def __init__(
        self,
        *,
        database: Any,
        user_id: str,
        conversation_id: str,
        call_id: str,
        encrypted: bool,
        keys: Optional[Mapping[str, Any]],
        initial_idempotency_keys: Set[str],
        initial_ext_msg_ids: Dict[str, str],
        notify_history_changed: Optional[HistoryChangedNotifier] = None,
    ) -> None:
        self._database = database
        self._user_id = user_id
        self._conversation_id = conversation_id
        self._call_id = call_id
        self._encrypted = encrypted
        self._keys = dict(keys) if keys else None
        self._applied_keys: Set[str] = set(initial_idempotency_keys)
        # Stable mapping: realtime external_id -> latest canonical _msg_id (NEVER stale integer index!)
        self._ext_msg_ids: Dict[str, str] = dict(initial_ext_msg_ids)
        self._notify = notify_history_changed
        self._sync_lock = threading.Lock()
        self._lease_lost = threading.Event()
        self._tail_task: Optional[asyncio.Task[Tuple[str, ...]]] = None
        self.persisted_count: int = 0
        self.failed_count: int = 0
        self.last_error_type: Optional[str] = None

    def mark_lease_lost(self) -> None:
        """Immediately fence off all subsequent DB writes to prevent split-brain."""
        self._lease_lost.set()

    @property
    def is_lease_lost(self) -> bool:
        return self._lease_lost.is_set()

    def _apply_sync_locked(self, wb: SessionWriteBackEvent) -> Tuple[str, ...]:
        with self._sync_lock:
            return self._apply_sync(wb)

    def _apply_sync(self, wb: SessionWriteBackEvent) -> Tuple[str, ...]:
        if self._lease_lost.is_set():
            raise RealtimeLeaseLostError(
                "Realtime call lease lost; refusing session write-back to prevent split-brain"
            )
        if self._encrypted and not (self._keys and self._keys.get("k_conv")):
            raise ValueError("Encrypted conversation requires K_conv for realtime write-back")

        if wb.idempotency_key and wb.idempotency_key in self._applied_keys:
            return ()

        if wb.operation == "append":
            flops_msgs: List[Dict[str, Any]] = []
            meta_pairs: List[Tuple[Optional[str], str]] = []
            for raw in wb.messages:
                fm, ext_id, assigned_id = _to_flops_message(
                    raw,
                    call_id=self._call_id,
                    idempotency_key=wb.idempotency_key,
                )
                flops_msgs.append(fm)
                meta_pairs.append((ext_id, assigned_id))
            if not flops_msgs:
                if wb.idempotency_key:
                    self._applied_keys.add(wb.idempotency_key)
                return ()

            def _do_append(conn: sqlite3.Connection) -> Tuple[Tuple[str, ...], Dict[str, str]]:
                self._database.append_messages(
                    self._conversation_id,
                    flops_msgs,
                    owner_id=self._user_id,
                    keys=self._keys,
                )
                stored_ids: List[str] = []
                ext_updates: Dict[str, str] = {}
                for ext_id, assigned_id in meta_pairs:
                    resolved = realtime_data.resolve_appended_msg_id_in_tx(
                        conn,
                        conversation_id=self._conversation_id,
                        user_id=self._user_id,
                        assigned_msg_id=assigned_id,
                        target_ext=ext_id,
                    )
                    final_id = resolved or assigned_id
                    stored_ids.append(final_id)
                    if ext_id:
                        ext_updates[ext_id] = final_id
                return tuple(stored_ids), ext_updates

            stored_tuple, ext_updates = realtime_data.run_in_immediate_tx(_do_append)
            # Only mutate in-memory identity cache AFTER SQLite COMMIT succeeds!
            self._ext_msg_ids.update(ext_updates)
            if wb.idempotency_key:
                self._applied_keys.add(wb.idempotency_key)
            self.persisted_count += 1
            return stored_tuple

        # wb.operation == "replace" — identity lookup AND replace execute atomically inside ONE BEGIN IMMEDIATE!
        target_ext = wb.replaces_external_id or wb.item_id or ""
        if not target_ext or not wb.messages:
            raise ValueError("replace write-back requires replaces_external_id and at least one message")

        def _do_replace(conn: sqlite3.Connection) -> Tuple[Tuple[str, ...], Dict[str, str]]:
            hint_id = self._ext_msg_ids.get(target_ext)
            loc = realtime_data.locate_canonical_target_in_tx(
                conn,
                conversation_id=self._conversation_id,
                user_id=self._user_id,
                target_ext=target_ext,
                hint_msg_id=hint_id,
            )
            if loc is None:
                # Target was never persisted: append cleanly inside the same tx so transcript is not lost.
                fm, ext_id, assigned_id = _to_flops_message(
                    wb.messages[0],
                    call_id=self._call_id,
                    idempotency_key=wb.idempotency_key,
                )
                self._database.append_messages(
                    self._conversation_id,
                    [fm],
                    owner_id=self._user_id,
                    keys=self._keys,
                )
                resolved = realtime_data.resolve_appended_msg_id_in_tx(
                    conn,
                    conversation_id=self._conversation_id,
                    user_id=self._user_id,
                    assigned_msg_id=assigned_id,
                    target_ext=ext_id or target_ext,
                )
                final_id = resolved or assigned_id
                ext_updates: Dict[str, str] = {target_ext: final_id}
                if ext_id:
                    ext_updates[ext_id] = final_id
                return (final_id,), ext_updates

            logical_idx, current_msg_id = loc
            replacement, ext_id, _ = _to_flops_message(
                wb.messages[0],
                call_id=self._call_id,
                idempotency_key=wb.idempotency_key,
                override_msg_id=current_msg_id,
                is_replacement=True,
            )
            self._database.replace_message(
                self._conversation_id,
                logical_idx,
                replacement,
                owner_id=self._user_id,
                keys=self._keys,
            )
            succ = message_data.current_successor(
                self._conversation_id, current_msg_id, owner_id=self._user_id
            )
            final_id = succ if (isinstance(succ, str) and succ) else current_msg_id
            ext_updates = {target_ext: final_id}
            if ext_id:
                ext_updates[ext_id] = final_id
            return (final_id,), ext_updates

        stored_tuple, ext_updates = realtime_data.run_in_immediate_tx(_do_replace)
        # Only mutate in-memory identity cache AFTER SQLite COMMIT succeeds!
        self._ext_msg_ids.update(ext_updates)
        if wb.idempotency_key:
            self._applied_keys.add(wb.idempotency_key)
        self.persisted_count += 1
        return stored_tuple

    def submit(self, wb: SessionWriteBackEvent) -> asyncio.Task[Tuple[str, ...]]:
        """Synchronously enqueue ``wb`` onto the strict FIFO un-cancelled write chain.

        Call this immediately upon receiving a ``SessionWriteBackEvent`` before any
        ``await`` so cancelling the consumer task can NEVER drop the write-back.
        """
        prev = self._tail_task

        async def _step() -> Tuple[str, ...]:
            if prev is not None:
                try:
                    await prev
                except BaseException:
                    # Previous step's exception is logged by its own _step() and
                    # observed by its awaiter / drain(); do not stall subsequent items.
                    pass
            try:
                stored_ids = await asyncio.to_thread(self._apply_sync_locked, wb)
            except RealtimeLeaseLostError:
                self.failed_count += 1
                self.last_error_type = "RealtimeLeaseLostError"
                logger.warning(
                    "realtime write-back aborted due to lost lease conv=%s call=%s op=%s idem=%s",
                    self._conversation_id,
                    self._call_id,
                    wb.operation,
                    wb.idempotency_key,
                )
                raise
            except Exception as exc:
                self.failed_count += 1
                self.last_error_type = type(exc).__name__
                # Sanitized structured error log: never emit message payloads or raw exception
                # strings that might contain plaintext from encrypted conversations.
                logger.error(
                    "realtime write-back persistence failed conv=%s call=%s op=%s idem=%s err=%s",
                    self._conversation_id,
                    self._call_id,
                    wb.operation,
                    wb.idempotency_key,
                    type(exc).__name__,
                )
                raise
            if stored_ids and self._notify is not None:
                try:
                    self._notify(self._user_id, self._conversation_id)
                except Exception:
                    logger.warning(
                        "realtime history_changed notify failed conv=%s call=%s",
                        self._conversation_id,
                        self._call_id,
                    )
            return stored_ids

        task = asyncio.create_task(_step(), name=f"rt-wb-{self._call_id}")
        self._tail_task = task
        return task

    async def apply(self, wb: SessionWriteBackEvent) -> Tuple[str, ...]:
        """Submit ``wb`` onto the FIFO write chain and await its result safely."""
        task = self.submit(wb)
        return await asyncio.shield(task)

    async def drain(self) -> int:
        """Wait for ALL previously submitted write-backs to finish committing.

        Returns the cumulative count of failed write-backs (``self.failed_count``).
        """
        while True:
            tail = self._tail_task
            if tail is None:
                break
            if tail.done():
                # Retrieve any unconsumed exception to avoid asyncio unretrieved-task warnings.
                if not tail.cancelled():
                    _ = tail.exception()
                if self._tail_task is tail:
                    break
                continue
            try:
                await asyncio.shield(tail)
            except BaseException:
                # Error already logged in _step(); keep draining any newer tail
                if self._tail_task is tail:
                    break
        return self.failed_count


__all__ = [
    "HistoryChangedNotifier",
    "LoadedRealtimeHistory",
    "RealtimeLeaseLostError",
    "RealtimeSessionWriteBackApplier",
    "build_product_realtime_seed",
    "load_active_compaction_record",
    "load_session_history_for_realtime",
]
