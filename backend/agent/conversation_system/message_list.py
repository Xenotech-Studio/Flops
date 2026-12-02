"""Tracked ``list`` implementation for ``Session.messages``.

Preserves full Python ``list`` / ``dict`` semantics (including ``isinstance(..., list)``,
``json.dumps``, ``orjson.dumps``, slicing, and nested in-place mutations) while tracking
minimal write deltas (``tail_cut``, ``overlay_dirty``, staged tail) in O(1)/O(k).

Wrapping of individual message dicts and nested containers is strictly lazy on access so
loading large conversations incurs zero eager per-message wrapper overhead.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import (
    Any,
    Callable,
    Deque,
    Dict,
    Iterable,
    Iterator,
    List,
    Optional,
    Sequence,
    Set,
    SupportsIndex,
    Tuple,
    Union,
    cast,
    overload,
)
import weakref
from typing_extensions import override

from .data.message import HistoryHead, canonical_message_slot


@dataclass(frozen=True)
class MessageDelta:
    """Minimal structural and in-place mutation summary since the last committed head."""

    tail_cut: int
    overlay_indices: Tuple[int, ...]
    staged_tail_len: int
    is_truncation: bool


def _wrap_nested(value: Any, on_dirty: Callable[[], None]) -> Any:
    """Lazily wrap plain nested ``dict``/``list`` values so deep mutations notify ``on_dirty``."""
    if isinstance(value, (_TrackedDict, _TrackedList)):
        return value
    if isinstance(value, dict):
        return _TrackedDict(cast(Dict[str, Any], value), on_dirty)
    if isinstance(value, list):
        return _TrackedList(cast(List[Any], value), on_dirty)
    return value


class _TrackedDict(dict[str, Any]):
    """A ``dict`` subclass that notifies ``on_dirty`` on any direct or nested mutation."""

    __slots__ = ("_on_dirty",)

    def __init__(self, initial: Dict[str, Any], on_dirty: Callable[[], None]) -> None:
        super().__init__(initial)
        self._on_dirty: Callable[[], None] = on_dirty

    def _notify(self) -> None:
        self._on_dirty()

    @override
    def __getitem__(self, key: str) -> Any:
        val = super().__getitem__(key)
        wrapped = _wrap_nested(val, self._on_dirty)
        if wrapped is not val:
            super().__setitem__(key, wrapped)
        return wrapped

    @override
    def get(self, key: str, default: Any = None, /) -> Any:  # type: ignore[override]
        if key not in self:
            return default
        return self[key]

    @override
    def __setitem__(self, key: str, value: Any) -> None:
        super().__setitem__(key, value)
        self._notify()

    @override
    def __delitem__(self, key: str) -> None:
        super().__delitem__(key)
        self._notify()

    @override
    def pop(self, key: str, *args: Any) -> Any:
        existed = key in self
        res = super().pop(key, *args)
        if existed:
            self._notify()
        return res

    @override
    def popitem(self) -> Tuple[str, Any]:
        res = super().popitem()
        self._notify()
        return res

    @override
    def clear(self) -> None:
        if len(self):
            super().clear()
            self._notify()

    @override
    def update(self, *args: Any, **kwargs: Any) -> None:
        if args or kwargs:
            super().update(*args, **kwargs)
            self._notify()

    @override
    def setdefault(self, key: str, default: Any = None, /) -> Any:
        if key not in self:
            wrapped = _wrap_nested(default, self._on_dirty)
            super().__setitem__(key, wrapped)
            self._notify()
            return wrapped
        return self[key]

    @override
    def __ior__(self, other: Any) -> "_TrackedDict":  # type: ignore[override]
        super().__ior__(other)
        self._notify()
        return self

    @override
    def values(self) -> Any:
        return [self[k] for k in self.keys()]

    @override
    def items(self) -> Any:
        return [(k, self[k]) for k in self.keys()]


class _TrackedList(list[Any]):
    """A ``list`` subclass that notifies ``on_dirty`` on any direct or nested mutation."""

    __slots__ = ("_on_dirty",)

    def __init__(self, initial: Iterable[Any], on_dirty: Callable[[], None]) -> None:
        super().__init__(initial)
        self._on_dirty: Callable[[], None] = on_dirty

    def _wrap_at(self, idx: int) -> Any:
        val = super().__getitem__(idx)
        wrapped = _wrap_nested(val, self._on_dirty)
        if wrapped is not val:
            super().__setitem__(idx, wrapped)
        return wrapped

    @overload
    def __getitem__(self, index: SupportsIndex, /) -> Any: ...
    @overload
    def __getitem__(self, index: slice, /) -> List[Any]: ...

    @override
    def __getitem__(self, index: Union[SupportsIndex, slice], /) -> Any:
        if isinstance(index, slice):
            indices = range(*index.indices(len(self)))
            return [self._wrap_at(i) for i in indices]
        idx = index.__index__()
        if idx < 0:
            idx += len(self)
        return self._wrap_at(idx)

    @override
    def __iter__(self) -> Iterator[Any]:
        for i in range(len(self)):
            yield self._wrap_at(i)

    @override
    def __reversed__(self) -> Iterator[Any]:
        for i in range(len(self) - 1, -1, -1):
            yield self._wrap_at(i)

    @override
    def __setitem__(self, index: Any, value: Any, /) -> None:
        super().__setitem__(index, value)
        self._on_dirty()

    @override
    def __delitem__(self, index: Any, /) -> None:
        super().__delitem__(index)
        self._on_dirty()

    @override
    def append(self, item: Any, /) -> None:
        super().append(item)
        self._on_dirty()

    @override
    def extend(self, iterable: Iterable[Any], /) -> None:
        items = list(iterable)
        if items:
            super().extend(items)
            self._on_dirty()

    @override
    def insert(self, index: SupportsIndex, item: Any, /) -> None:
        super().insert(index, item)
        self._on_dirty()

    @override
    def pop(self, index: SupportsIndex = -1, /) -> Any:
        val = super().pop(index)
        self._on_dirty()
        return val

    @override
    def remove(self, value: Any, /) -> None:
        super().remove(value)
        self._on_dirty()

    @override
    def clear(self) -> None:
        if len(self):
            super().clear()
            self._on_dirty()

    @override
    def reverse(self) -> None:
        if len(self) > 1:
            super().reverse()
            self._on_dirty()

    @override
    def sort(self, *, key: Any = None, reverse: bool = False) -> None:
        if len(self) > 1:
            super().sort(key=key, reverse=reverse)
            self._on_dirty()

    @override
    def __iadd__(self, other: Iterable[Any], /) -> "_TrackedList":
        self.extend(other)
        return self

    @override
    def __imul__(self, n: SupportsIndex, /) -> "_TrackedList":
        super().__imul__(n)
        self._on_dirty()
        return self


class _TrackedMessage(_TrackedDict):
    """Top-level message dict owned by a ``MessageList``."""

    __slots__ = ("_owner_ref", "_base_slot")

    def __init__(
        self,
        initial: Dict[str, Any],
        owner: "MessageList",
        slot: int,
    ) -> None:
        self._owner_ref: weakref.ref[MessageList] = weakref.ref(owner)
        self._base_slot: int = slot
        super().__init__(initial, self._mark_owner_dirty)

    def _mark_owner_dirty(self) -> None:
        owner = self._owner_ref()
        if owner is not None:
            owner._mark_message_dirty(self)  # pyright: ignore[reportPrivateUsage]

    def owner(self) -> Optional["MessageList"]:
        return self._owner_ref()


class MessageList(list[Dict[str, Any]]):
    """Delta-tracking ``list`` for ``Session.messages``.

    Invariant:
      - ``0 <= _tail_cut <= _tracked_base_count`` and ``_tail_cut <= len(self)``.
      - Slots ``0 .. _tail_cut - 1`` retain their committed identity/order, except indices
        in ``_overlay_dirty`` which were mutated in place.
      - Slots ``_tail_cut .. len(self) - 1`` are pending tail messages to persist.
      - If ``_tail_cut < _tracked_base_count``, persisted messages from ``_tail_cut``
        onward were truncated or spliced.
    """

    def __init__(
        self,
        initial: Optional[Iterable[Dict[str, Any]]] = None,
        *,
        head: Optional[HistoryHead] = None,
        conversation_id: str = "",
        owner_id: str = "",
    ) -> None:
        super().__init__(initial or ())
        self._conversation_id: str = conversation_id
        self._owner_id: str = owner_id
        self._base_head: Optional[HistoryHead] = head
        base_len = len(self)
        self._tracked_base_count: int = head.canonical_count if head is not None else base_len
        self._tail_cut: int = min(base_len, self._tracked_base_count)
        self._overlay_dirty: Set[int] = set()
        self._suppress_dirty: bool = False
        # Coordinates external transactional appends (durable_input.deliver) with the
        # immediately following ``session.append(msg)`` in flops_runner.
        self._expected_external_tail: Deque[Tuple[str, HistoryHead]] = deque()

    # ── Binding & Delta Introspection ───────────────────────────────────────

    @property
    def base_head(self) -> Optional[HistoryHead]:
        return self._base_head

    @property
    def conversation_id(self) -> str:
        return self._conversation_id

    @property
    def owner_id(self) -> str:
        return self._owner_id

    def is_bound_to(self, conversation_id: str, owner_id: str = "") -> bool:
        if not conversation_id or self._conversation_id != conversation_id:
            return False
        if owner_id and self._owner_id and self._owner_id != owner_id:
            return False
        return self._base_head is not None

    def bind_context(self, conversation_id: str, owner_id: str = "") -> None:
        if conversation_id and not self._conversation_id:
            self._conversation_id = conversation_id
        if owner_id and not self._owner_id:
            self._owner_id = owner_id

    @property
    def has_pending_changes(self) -> bool:
        return (
            self._tail_cut < self._tracked_base_count
            or bool(self._overlay_dirty)
            or len(self) > self._tail_cut
        )

    def delta(self) -> MessageDelta:
        return MessageDelta(
            tail_cut=self._tail_cut,
            overlay_indices=tuple(sorted(self._overlay_dirty)),
            staged_tail_len=max(0, len(self) - self._tail_cut),
            is_truncation=self._tail_cut < self._tracked_base_count,
        )

    def raw_at(self, index: int) -> Dict[str, Any]:
        """Direct index access without allocating a tracking wrapper."""
        return super().__getitem__(index)

    def contains_id(self, msg_id: str) -> bool:
        """O(1) membership check by ``_msg_id`` using staged tail + SQLite PK when bound."""
        if not msg_id:
            return False
        # 1. Check staged tail (typically 0..k elements).
        for i in range(self._tail_cut, len(self)):
            item = super().__getitem__(i)
            if isinstance(item, dict) and item.get("_msg_id") == msg_id:  # pyright: ignore[reportUnnecessaryIsInstance]
                return True
        # 2. Check persisted prefix via SQLite PK when bound.
        if self._base_head is not None and self._conversation_id:
            if self._tail_cut == 0 or self._base_head.canonical_count == 0:
                return False
            slot = canonical_message_slot(
                self._conversation_id, msg_id, owner_id=self._owner_id,
            )
            if slot is None:
                return False
            if self._tail_cut >= self._tracked_base_count:
                return slot <= self._base_head.leaf_storage_index
            anchor = super().__getitem__(self._tail_cut - 1)
            anchor_id = anchor.get("_msg_id") if isinstance(anchor, dict) else None  # pyright: ignore[reportUnnecessaryIsInstance]
            if isinstance(anchor_id, str) and anchor_id:
                anchor_slot = canonical_message_slot(
                    self._conversation_id, anchor_id, owner_id=self._owner_id,
                )
                if anchor_slot is not None:
                    return slot <= anchor_slot
        # 3. Unbound fallback: scan prefix.
        for i in range(self._tail_cut):
            item = super().__getitem__(i)
            if isinstance(item, dict) and item.get("_msg_id") == msg_id:  # pyright: ignore[reportUnnecessaryIsInstance]
                return True
        return False

    # ── Commit & External Writer Coordination ───────────────────────────────

    def expect_external_append(
        self, messages: Sequence[Dict[str, Any]], new_head: HistoryHead,
    ) -> None:
        """Record messages just committed by ``durable_input.deliver`` before ``session.append``."""
        self._expected_external_tail.clear()
        for msg in messages:
            mid = str(msg.get("_msg_id") or "")
            if mid:
                self._expected_external_tail.append((mid, new_head))

    def note_external_replace(
        self, index: int, message: Dict[str, Any], new_head: HistoryHead,
    ) -> None:
        """Reflect a committed single-slot ``replace_message`` (e.g. ``persist_message``)."""
        if 0 <= index < len(self):
            cur = super().__getitem__(index)
            if cur is message or (
                isinstance(cur, dict) and cur.get("_msg_id") == message.get("_msg_id")  # pyright: ignore[reportUnnecessaryIsInstance]
            ):
                self._overlay_dirty.discard(index)
                if self._base_head is not None and not self.has_pending_changes:
                    self._base_head = new_head
                    self._tracked_base_count = new_head.canonical_count
                    self._tail_cut = min(len(self), new_head.canonical_count)
                elif self._base_head is not None:
                    # Preserve pending tail/other overlay edits, advance base rev/epoch.
                    self._base_head = HistoryHead(
                        history_rev=new_head.history_rev,
                        prefix_epoch=new_head.prefix_epoch,
                        canonical_count=self._base_head.canonical_count,
                        leaf_msg_id=(
                            new_head.leaf_msg_id
                            if index == self._base_head.canonical_count - 1
                            else self._base_head.leaf_msg_id
                        ),
                        leaf_storage_index=self._base_head.leaf_storage_index,
                    )

    def commit_sync(
        self,
        new_head: HistoryHead,
        *,
        insert_at: Optional[int] = None,
        inserted_unseen: Sequence[Dict[str, Any]] = (),
        drop_indices: Sequence[int] = (),
    ) -> None:
        """Advance local state ONLY AFTER SQLite ``COMMIT`` has succeeded."""
        self._expected_external_tail.clear()
        old_cut = self._tail_cut
        if drop_indices:
            for idx in sorted(set(drop_indices), reverse=True):
                if 0 <= idx < len(self):
                    super().__delitem__(idx)
        if inserted_unseen and insert_at is not None:
            pos = max(0, min(insert_at, len(self)))
            super().__setitem__(slice(pos, pos), list(inserted_unseen))
            rebind_from = min(pos, old_cut)
        else:
            rebind_from = old_cut
        # Keep _base_slot accurate on any already-wrapped messages in the touched tail.
        for i in range(max(0, rebind_from), len(self)):
            item = super().__getitem__(i)
            if isinstance(item, _TrackedMessage):
                item._base_slot = i  # pyright: ignore[reportPrivateUsage]
        self._base_head = new_head
        self._tracked_base_count = len(self)
        self._tail_cut = len(self)
        self._overlay_dirty.clear()

    # ── Internal Tracking Helpers ───────────────────────────────────────────

    def _set_tail_cut(self, cut: int) -> None:
        new_cut = max(0, min(cut, self._tail_cut))
        if new_cut < self._tail_cut:
            self._tail_cut = new_cut
            if self._overlay_dirty:
                self._overlay_dirty = {i for i in self._overlay_dirty if i < new_cut}

    def _mark_message_dirty(self, msg: _TrackedMessage) -> None:
        if self._suppress_dirty:
            return
        slot = msg._base_slot  # pyright: ignore[reportPrivateUsage]
        if 0 <= slot < self._tail_cut and super().__getitem__(slot) is msg:
            self._overlay_dirty.add(slot)

    def _wrap_at(self, idx: int) -> Dict[str, Any]:
        item = super().__getitem__(idx)
        if isinstance(item, _TrackedMessage):
            item._base_slot = idx  # pyright: ignore[reportPrivateUsage]
            return item
        if isinstance(item, dict):  # pyright: ignore[reportUnnecessaryIsInstance]
            wrapped = _TrackedMessage(item, self, idx)
            super().__setitem__(idx, wrapped)
            return wrapped
        return item

    # ── Python list Overrides ───────────────────────────────────────────────

    @overload
    def __getitem__(self, index: SupportsIndex, /) -> Dict[str, Any]: ...
    @overload
    def __getitem__(self, index: slice, /) -> List[Dict[str, Any]]: ...

    @override
    def __getitem__(self, index: Union[SupportsIndex, slice], /) -> Any:
        if isinstance(index, slice):
            start, stop, step = index.indices(len(self))
            n = len(range(start, stop, step))
            if n <= 256:
                return [self._wrap_at(i) for i in range(start, stop, step)]
            return super().__getitem__(index)
        idx = index.__index__()
        if idx < 0:
            idx += len(self)
        return self._wrap_at(idx)

    @override
    def __iter__(self) -> Iterator[Dict[str, Any]]:
        n = len(self)
        if n <= 1024:
            for i in range(n):
                yield self._wrap_at(i)
            return
        yield from super().__iter__()

    @override
    def __reversed__(self) -> Iterator[Dict[str, Any]]:
        for i in range(len(self) - 1, -1, -1):
            yield self._wrap_at(i)

    @override
    def append(self, item: Dict[str, Any], /) -> None:
        if self._expected_external_tail:
            expected_id, expected_head = self._expected_external_tail[0]
            if isinstance(item, dict) and str(item.get("_msg_id") or "") == expected_id:  # pyright: ignore[reportUnnecessaryIsInstance]
                self._expected_external_tail.popleft()
                super().append(item)
                if self._tail_cut == self._tracked_base_count and len(self) == self._tail_cut + 1:
                    self._tail_cut += 1
                    self._tracked_base_count += 1
                    if not self._expected_external_tail:
                        self._base_head = expected_head
                return
            self._expected_external_tail.clear()
        super().append(item)

    @override
    def extend(self, iterable: Iterable[Dict[str, Any]], /) -> None:
        items = list(iterable)
        if not items:
            return
        if self._expected_external_tail:
            for item in items:
                self.append(item)
            return
        super().extend(items)

    @override
    def insert(self, index: SupportsIndex, item: Dict[str, Any], /) -> None:
        self._expected_external_tail.clear()
        n = len(self)
        idx = index.__index__()
        if idx < 0:
            idx = max(0, n + idx)
        elif idx > n:
            idx = n
        super().insert(idx, item)
        if idx < self._tail_cut:
            self._set_tail_cut(idx)

    @override
    def pop(self, index: SupportsIndex = -1, /) -> Dict[str, Any]:
        self._expected_external_tail.clear()
        n = len(self)
        idx = index.__index__()
        if idx < 0:
            idx += n
        val = super().pop(index)
        if idx < self._tail_cut:
            self._set_tail_cut(idx)
        return val

    @override
    def remove(self, value: Dict[str, Any], /) -> None:
        idx = super().index(value)
        del self[idx]

    @override
    def clear(self) -> None:
        self._expected_external_tail.clear()
        super().clear()
        self._set_tail_cut(0)

    @override
    def reverse(self) -> None:
        self._expected_external_tail.clear()
        if len(self) > 1:
            super().reverse()
            self._set_tail_cut(0)

    @override
    def sort(self, *, key: Any = None, reverse: bool = False) -> None:
        self._expected_external_tail.clear()
        if len(self) > 1:
            super().sort(key=key, reverse=reverse)
            self._set_tail_cut(0)

    @override
    def __delitem__(self, index: Union[SupportsIndex, slice], /) -> None:
        self._expected_external_tail.clear()
        n = len(self)
        if isinstance(index, slice):
            start, stop, step = index.indices(n)
            super().__delitem__(index)
            if step == 1:
                if start < stop and start < self._tail_cut:
                    self._set_tail_cut(start)
            else:
                deleted = range(start, stop, step)
                if deleted:
                    first = min(deleted[0], deleted[-1])
                    if first < self._tail_cut:
                        self._set_tail_cut(first)
            return
        idx = index.__index__()
        if idx < 0:
            idx += n
        super().__delitem__(idx)
        if idx < self._tail_cut:
            self._set_tail_cut(idx)

    @overload
    def __setitem__(self, index: SupportsIndex, value: Dict[str, Any], /) -> None: ...
    @overload
    def __setitem__(self, index: slice, value: Iterable[Dict[str, Any]], /) -> None: ...

    @override
    def __setitem__(self, index: Any, value: Any, /) -> None:
        self._expected_external_tail.clear()
        n = len(self)
        if isinstance(index, slice):
            typed_slice = cast(slice, index)
            # Fast path 1: ``msgs[:] = msgs`` is a no-op (e.g. flops_runner finalize).
            if typed_slice == slice(None) and value is self:
                return
            # Fast path 2: ``msgs[:] = new_seq`` — keep maximal identical prefix.
            if typed_slice == slice(None):
                new_items: List[Dict[str, Any]] = list(value)
                limit = min(self._tail_cut, len(new_items))
                prefix = 0
                while prefix < limit and super().__getitem__(prefix) is new_items[prefix]:
                    prefix += 1
                super().__setitem__(typed_slice, new_items)
                if prefix < self._tail_cut:
                    self._set_tail_cut(prefix)
                return
            start, stop, step = typed_slice.indices(n)
            new_slice_items: List[Dict[str, Any]] = list(value)
            super().__setitem__(typed_slice, new_slice_items)
            if step == 1:
                if start < self._tail_cut:
                    self._set_tail_cut(start)
            else:
                touched = range(start, stop, step)
                if touched:
                    first = min(touched[0], touched[-1])
                    if first < self._tail_cut:
                        self._set_tail_cut(first)
            return
        idx: int = index.__index__()
        if idx < 0:
            idx += n
        old_item: Dict[str, Any] = super().__getitem__(idx)
        new_item: Dict[str, Any] = value
        super().__setitem__(idx, new_item)
        if idx < self._tail_cut and new_item is not old_item:
            old_id: Any = old_item.get("_msg_id") if isinstance(old_item, dict) else None  # pyright: ignore[reportUnnecessaryIsInstance]
            new_id: Any = new_item.get("_msg_id") if isinstance(new_item, dict) else None  # pyright: ignore[reportUnnecessaryIsInstance]
            if old_id and new_id and old_id != new_id:
                self._set_tail_cut(idx)
            else:
                self._overlay_dirty.add(idx)

    @override
    def __iadd__(self, other: Iterable[Dict[str, Any]], /) -> "MessageList":
        self.extend(other)
        return self

    @override
    def __imul__(self, n: SupportsIndex, /) -> "MessageList":
        self._expected_external_tail.clear()
        factor = n.__index__()
        super().__imul__(factor)
        if factor <= 0:
            self._set_tail_cut(0)
        return self

    @override
    def copy(self) -> List[Dict[str, Any]]:
        return list(super().__iter__())


__all__ = ["MessageDelta", "MessageList"]
