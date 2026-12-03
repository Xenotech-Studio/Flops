"""Windowed, delta-tracking ``MutableSequence`` implementation for ``Session.messages``.

Supports both fully materialized histories (``window_start == 0``) and windowed
active-tail histories (``window_start > 0``) backed by a bounded SQLite loader plus
an O(1) point cache for pre-fetched boundary/reinject slots:

- Preserves standard Python ``MutableSequence`` semantics (``len``, indexing,
  slicing, ``append``/``del``/``pop``, ``in``/``index`` by element equality —
  never hijacking ``in`` for ID lookup — and ``==`` against plain ``list``).
- Tracks minimal write deltas (``tail_cut``, ``overlay_dirty``, staged tail) in
  O(1)/O(k) logical index space, including lazy nested ``dict``/``list`` mutation
  tracking.
- Forbids synchronous cache-miss I/O on a running ``asyncio`` event loop: any
  access to an unloaded prefix slot on the event loop raises ``RuntimeError``
  instead of silently blocking or materializing history.
"""
from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import MutableSequence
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

from .data.message import HistoryHead, canonical_prefix_membership


@dataclass(frozen=True)
class MessageDelta:
    """Minimal structural and in-place mutation summary since the last committed head."""

    tail_cut: int
    overlay_indices: Tuple[int, ...]
    staged_tail_len: int
    is_truncation: bool


def _is_on_running_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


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


SlotLoader = Callable[[int], Optional[Dict[str, Any]]]
RangeLoader = Callable[[int, int], List[Dict[str, Any]]]
ToolCallFinder = Callable[[str, Optional[int]], Optional[Dict[str, Any]]]


class MessageList(MutableSequence[Dict[str, Any]]):
    """Windowed, delta-tracking ``MutableSequence`` for ``Session.messages``.

    Invariant:
      - ``len(self) == _window_start + len(_window)``.
      - Loaded active tail lives in ``_window`` covering logical indices
        ``[_window_start, len(self))``.
      - Optional pre-fetched older slots (e.g. ``tail_start - 1``, ``reinject_indices``
        and their paired assistant calls) live in ``_point_cache`` keyed by logical index.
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
        window_start: int = 0,
        point_cache: Optional[Dict[int, Dict[str, Any]]] = None,
        slot_loader: Optional[SlotLoader] = None,
        range_loader: Optional[RangeLoader] = None,
        tool_call_finder: Optional[ToolCallFinder] = None,
        verified_prefix_epoch: Optional[int] = None,
        verified_prefix_until: int = 0,
    ) -> None:
        self._window_start: int = max(0, int(window_start))
        self._window: List[Dict[str, Any]] = list(initial or ())
        self._point_cache: Dict[int, Dict[str, Any]] = dict(point_cache) if point_cache else {}
        self._slot_loader: Optional[SlotLoader] = slot_loader
        self._range_loader: Optional[RangeLoader] = range_loader
        self._tool_call_finder: Optional[ToolCallFinder] = tool_call_finder
        self._verified_prefix_epoch: Optional[int] = verified_prefix_epoch
        self._verified_prefix_until: int = max(0, int(verified_prefix_until))

        self._conversation_id: str = conversation_id
        self._owner_id: str = owner_id
        self._base_head: Optional[HistoryHead] = head
        base_len = self._window_start + len(self._window)
        self._tracked_base_count: int = head.canonical_count if head is not None else base_len
        self._tail_cut: int = min(base_len, self._tracked_base_count)
        self._overlay_dirty: Set[int] = set()
        self._suppress_dirty: bool = False
        # Coordinates external transactional appends (durable_input.deliver) with the
        # immediately following ``session.append(msg)`` in flops_runner.
        self._expected_external_tail: Deque[Tuple[str, HistoryHead]] = deque()

    # ── Window & Binding Introspection ──────────────────────────────────────

    @property
    def window_start(self) -> int:
        return self._window_start

    @property
    def is_windowed(self) -> bool:
        return self._window_start > 0

    @property
    def loaded_window_len(self) -> int:
        return len(self._window)

    @property
    def point_cache_indices(self) -> Tuple[int, ...]:
        return tuple(sorted(self._point_cache.keys()))

    def is_loaded(self, index: int) -> bool:
        n = len(self)
        if index < 0:
            index += n
        if index < 0 or index >= n:
            return False
        return index >= self._window_start or index in self._point_cache

    def has_verified_prefix(self, until: int, expected_epoch: Optional[int] = None) -> bool:
        """True if ``[0, until)`` was authenticated at open time and untouched in memory."""
        if until <= 0:
            return True
        if self._verified_prefix_epoch is None or self._verified_prefix_until < until:
            return False
        if self._base_head is None:
            return False
        if expected_epoch is not None and self._verified_prefix_epoch != expected_epoch:
            return False
        if self._base_head.prefix_epoch != self._verified_prefix_epoch:
            return False
        if self._tail_cut < until:
            return False
        if any(i < until for i in self._overlay_dirty):
            return False
        return True

    def mark_prefix_verified(self, epoch: int, until: int) -> None:
        self._verified_prefix_epoch = int(epoch)
        self._verified_prefix_until = max(0, int(until))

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

    # ── Guarded On-Demand Loading & Explicit Batching ───────────────────────

    def _guard_sync_miss(self, index: int) -> None:
        if _is_on_running_event_loop():
            raise RuntimeError(
                "Synchronous cache-miss I/O on asyncio event loop is forbidden "
                f"(conv={self._conversation_id!r}, index={index}, "
                f"window_start={self._window_start}); prefetch off-loop or use "
                "bounded Session/Database queries."
            )

    def _fetch_prefix_slot(self, index: int) -> Dict[str, Any]:
        cached = self._point_cache.get(index)
        if cached is not None:
            return cached
        self._guard_sync_miss(index)
        msg: Optional[Dict[str, Any]] = None
        if self._slot_loader is not None:
            msg = self._slot_loader(index)
        elif self._range_loader is not None:
            rows = self._range_loader(index, index + 1)
            msg = rows[0] if rows else None
        if msg is None:
            raise IndexError(
                f"Unloaded message slot {index} unavailable "
                f"(conv={self._conversation_id!r}, window_start={self._window_start})"
            )
        self._point_cache[index] = msg
        return msg

    def prefetch_indices(self, indices: Iterable[int]) -> None:
        """Explicitly pre-fetch prefix indices into ``_point_cache`` (off-loop)."""
        n = len(self)
        missing = sorted({
            int(i) for i in indices
            if 0 <= int(i) < self._window_start and int(i) < n and int(i) not in self._point_cache
        })
        if not missing:
            return
        self._guard_sync_miss(missing[0])
        for idx in missing:
            self._fetch_prefix_slot(idx)

    def expand_window_to(self, new_start: int) -> None:
        """Explicitly pull ``[new_start, _window_start)`` into the active window (off-loop)."""
        target = max(0, min(int(new_start), self._window_start))
        if target >= self._window_start:
            return
        self._guard_sync_miss(target)
        old_start = self._window_start
        prefix_rows: List[Dict[str, Any]] = []
        if self._range_loader is not None:
            loaded = self._range_loader(target, old_start)
            if len(loaded) == (old_start - target):
                prefix_rows = loaded
        if not prefix_rows:
            prefix_rows = [self._fetch_prefix_slot(i) for i in range(target, old_start)]
        # Preserve any already-cached / edited dicts from _point_cache.
        for offset in range(len(prefix_rows)):
            logical_idx = target + offset
            cached = self._point_cache.pop(logical_idx, None)
            if cached is not None:
                prefix_rows[offset] = cached
        self._window = prefix_rows + self._window
        self._window_start = target

    def iter_batches(
        self,
        *,
        start: int = 0,
        end: Optional[int] = None,
        batch_size: int = 500,
    ) -> Iterator[List[Dict[str, Any]]]:
        """Explicit bounded batch iteration over ``[start, end)`` without materializing all N."""
        n = len(self)
        lo = max(0, int(start))
        hi = n if end is None else min(n, max(lo, int(end)))
        step = max(1, int(batch_size))
        pos = lo
        while pos < hi:
            chunk_end = min(hi, pos + step)
            if pos >= self._window_start:
                yield [
                    self._window[i - self._window_start]
                    for i in range(pos, chunk_end)
                ]
            elif chunk_end <= self._window_start:
                # Prefix chunk: check if all cached first; if any missing, fetch batch off-loop.
                if all(i in self._point_cache for i in range(pos, chunk_end)):
                    yield [self._point_cache[i] for i in range(pos, chunk_end)]
                else:
                    self._guard_sync_miss(pos)
                    if self._range_loader is not None:
                        fetched = self._range_loader(pos, chunk_end)
                        # Overlay any in-memory cached/mutated prefix entries.
                        batch: List[Dict[str, Any]] = []
                        for off, row in enumerate(fetched):
                            idx = pos + off
                            batch.append(self._point_cache.get(idx, row))
                        yield batch
                    else:
                        yield [self._fetch_prefix_slot(i) for i in range(pos, chunk_end)]
            else:
                # Straddles _window_start: split at boundary cleanly.
                chunk_end = self._window_start
                continue
            pos = chunk_end

    def raw_at(self, index: int) -> Dict[str, Any]:
        """Direct logical index access without allocating a tracking wrapper."""
        n = len(self)
        if index < 0:
            index += n
        if index < 0 or index >= n:
            raise IndexError("message index out of range")
        if index >= self._window_start:
            return self._window[index - self._window_start]
        return self._fetch_prefix_slot(index)

    def find_loaded_by_ids(self, msg_ids: Set[str]) -> Optional[Dict[str, Any]]:
        """Newest-first search strictly within loaded window and point cache (zero I/O)."""
        if not msg_ids:
            return None
        for i in range(len(self._window) - 1, -1, -1):
            msg = self._window[i]
            if str(msg.get("_msg_id") or "") in msg_ids:
                return msg
        if self._point_cache:
            for idx in sorted(self._point_cache.keys(), reverse=True):
                msg = self._point_cache[idx]
                if str(msg.get("_msg_id") or "") in msg_ids:
                    return msg
        return None

    def try_recent_matching_loaded(
        self,
        predicate: Callable[[Dict[str, Any]], bool],
        *,
        limit: int,
    ) -> Optional[List[Dict[str, Any]]]:
        """Return up to ``limit`` newest matching messages if satisfied without I/O, else ``None``."""
        if limit <= 0:
            return []
        collected: List[Dict[str, Any]] = []
        for i in range(len(self._window) - 1, -1, -1):
            msg = self._window[i]
            if predicate(msg):
                collected.append(msg)
                if len(collected) >= limit:
                    collected.reverse()
                    return collected
        if self._window_start == 0:
            collected.reverse()
            return collected
        return None

    def recent_matching(
        self,
        predicate: Callable[[Dict[str, Any]], bool],
        *,
        limit: int,
        batch_size: int = 64,
    ) -> List[Dict[str, Any]]:
        """Collect up to ``limit`` newest matching messages in chronological order.

        Scans the loaded window first; only when fewer than ``limit`` matches exist
        and ``window_start > 0`` does it walk backward in bounded batches (guarded
        off the asyncio event loop).
        """
        if limit <= 0:
            return []
        fast = self.try_recent_matching_loaded(predicate, limit=limit)
        if fast is not None:
            return fast
        collected: List[Dict[str, Any]] = []
        for i in range(len(self._window) - 1, -1, -1):
            msg = self._window[i]
            if predicate(msg):
                collected.append(msg)
                if len(collected) >= limit:
                    collected.reverse()
                    return collected
        step = max(1, int(batch_size))
        pos = self._window_start
        while pos > 0 and len(collected) < limit:
            lo = max(0, pos - step)
            if all(i in self._point_cache for i in range(lo, pos)):
                for i in range(pos - 1, lo - 1, -1):
                    msg = self._point_cache[i]
                    if predicate(msg):
                        collected.append(msg)
                        if len(collected) >= limit:
                            break
            else:
                self._guard_sync_miss(pos - 1)
                if self._range_loader is not None:
                    fetched = self._range_loader(lo, pos)
                    for off in range(len(fetched) - 1, -1, -1):
                        idx = lo + off
                        msg = self._point_cache.get(idx, fetched[off])
                        if predicate(msg):
                            collected.append(msg)
                            if len(collected) >= limit:
                                break
                else:
                    for i in range(pos - 1, lo - 1, -1):
                        msg = self._fetch_prefix_slot(i)
                        if predicate(msg):
                            collected.append(msg)
                            if len(collected) >= limit:
                                break
            pos = lo
        collected.reverse()
        return collected

    def try_recent_suffix_loaded(
        self,
        stop_predicate: Callable[[Dict[str, Any]], bool],
        *,
        count: int,
    ) -> Optional[List[Dict[str, Any]]]:
        """Return suffix from the ``count``-th newest ``stop_predicate`` match if in loaded window."""
        if count <= 0:
            return []
        hits = 0
        for i in range(len(self._window) - 1, -1, -1):
            if stop_predicate(self._window[i]):
                hits += 1
                if hits >= count:
                    return list(self._window[i:])
        if self._window_start == 0:
            return list(self._window)
        return None

    def recent_suffix_covering(
        self,
        stop_predicate: Callable[[Dict[str, Any]], bool],
        *,
        count: int,
        batch_size: int = 64,
    ) -> List[Dict[str, Any]]:
        """Return chronological tail suffix covering up to ``count`` newest ``stop_predicate`` matches.

        Uses the loaded window with zero I/O when sufficient; otherwise walks backward
        in bounded batches off the asyncio event loop and stops as soon as ``count``
        matches are reached.
        """
        if count <= 0:
            return []
        fast = self.try_recent_suffix_loaded(stop_predicate, count=count)
        if fast is not None:
            return fast
        hits = 0
        rev_suffix: List[Dict[str, Any]] = []
        for i in range(len(self._window) - 1, -1, -1):
            msg = self._window[i]
            rev_suffix.append(msg)
            if stop_predicate(msg):
                hits += 1
                if hits >= count:
                    rev_suffix.reverse()
                    return rev_suffix
        step = max(1, int(batch_size))
        pos = self._window_start
        while pos > 0 and hits < count:
            lo = max(0, pos - step)
            if all(i in self._point_cache for i in range(lo, pos)):
                for i in range(pos - 1, lo - 1, -1):
                    msg = self._point_cache[i]
                    rev_suffix.append(msg)
                    if stop_predicate(msg):
                        hits += 1
                        if hits >= count:
                            break
            else:
                self._guard_sync_miss(pos - 1)
                if self._range_loader is not None:
                    fetched = self._range_loader(lo, pos)
                    for off in range(len(fetched) - 1, -1, -1):
                        idx = lo + off
                        msg = self._point_cache.get(idx, fetched[off])
                        rev_suffix.append(msg)
                        if stop_predicate(msg):
                            hits += 1
                            if hits >= count:
                                break
                else:
                    for i in range(pos - 1, lo - 1, -1):
                        msg = self._fetch_prefix_slot(i)
                        rev_suffix.append(msg)
                        if stop_predicate(msg):
                            hits += 1
                            if hits >= count:
                                break
            pos = lo
        rev_suffix.reverse()
        return rev_suffix

    # ── Framework Compaction & Session Query Hooks ──────────────────────────

    def find_tool_call_message(
        self, tool_call_id: str, *, before_index: Optional[int] = None,
    ) -> Optional[Dict[str, Any]]:
        """Resolve the latest assistant message carrying ``tool_call_id`` without prefix scans."""
        if not tool_call_id:
            return None
        n = len(self)
        upper = n if before_index is None else min(n, max(0, int(before_index)))
        # 1. Search loaded active window newest-first.
        win_hi = upper - 1
        win_lo = self._window_start
        for i in range(win_hi, win_lo - 1, -1):
            msg = self._window[i - self._window_start]
            if self._msg_has_tool_call(msg, tool_call_id):
                return msg
        # 2. Search pre-fetched point cache newest-first (hits reinject parents in O(1) on event loop!).
        if self._point_cache:
            for i in sorted(self._point_cache.keys(), reverse=True):
                if i < upper and self._msg_has_tool_call(self._point_cache[i], tool_call_id):
                    return self._point_cache[i]
        # 3. Off-loop bounded DB lookup if windowed.
        if self._window_start > 0 and self._tool_call_finder is not None:
            self._guard_sync_miss(max(0, upper - 1))
            return self._tool_call_finder(tool_call_id, upper)
        return None

    def resolve_tool_names(
        self, needed_ids: Set[str], *, max_index: Optional[int] = None,
    ) -> Dict[str, str]:
        """Resolve ``tool_call_id -> function.name`` for IDs not found in the active tail."""
        if not needed_ids:
            return {}
        out: Dict[str, str] = {}
        remaining = set(needed_ids)
        upper = len(self) if max_index is None else min(len(self), max(0, int(max_index)))
        # Check point cache first (zero I/O, event-loop safe).
        for idx in sorted(self._point_cache.keys(), reverse=True):
            if not remaining:
                break
            if idx >= upper:
                continue
            self._extract_tool_names(self._point_cache[idx], remaining, out)
        # Off-loop bounded fallback per still-unresolved ID.
        if remaining and self._window_start > 0 and self._tool_call_finder is not None:
            self._guard_sync_miss(max(0, upper - 1))
            for tcid in list(remaining):
                parent = self._tool_call_finder(tcid, upper)
                if parent is not None:
                    self._extract_tool_names(parent, remaining, out)
        return out

    @staticmethod
    def _msg_has_tool_call(msg: Dict[str, Any], tool_call_id: str) -> bool:
        if msg.get("role") != "assistant":
            return False
        tcs = msg.get("tool_calls")
        if isinstance(tcs, list):
            for tc in cast(List[Any], tcs):
                if isinstance(tc, dict) and cast(Dict[str, Any], tc).get("id") == tool_call_id:
                    return True
        return False

    @staticmethod
    def _extract_tool_names(msg: Dict[str, Any], remaining: Set[str], out: Dict[str, str]) -> None:
        if msg.get("role") != "assistant":
            return
        tcs = msg.get("tool_calls")
        if not isinstance(tcs, list):
            return
        found: Dict[str, str] = {}
        for tc in cast(List[Any], tcs):
            if not isinstance(tc, dict):
                continue
            tc_d = cast(Dict[str, Any], tc)
            tcid = tc_d.get("id")
            fn = tc_d.get("function")
            name = cast(Dict[str, Any], fn).get("name") if isinstance(fn, dict) else None
            if isinstance(tcid, str) and isinstance(name, str):
                found[tcid] = name
        for tcid, name in found.items():
            if tcid in remaining:
                out[tcid] = name
                remaining.discard(tcid)

    def contains_id(self, msg_id: str) -> bool:
        """O(1) membership check by ``_msg_id`` using loaded tail + SQLite PK when bound."""
        if not msg_id:
            return False
        # 1. Check staged tail / loaded window (newest-first).
        staged_lo = max(self._tail_cut, self._window_start)
        for i in range(len(self) - 1, staged_lo - 1, -1):
            item = self._window[i - self._window_start]
            if isinstance(item, dict) and item.get("_msg_id") == msg_id:  # pyright: ignore[reportUnnecessaryIsInstance]
                return True
        # 2. Check loaded committed window slots.
        for i in range(min(staged_lo, len(self)) - 1, self._window_start - 1, -1):
            item = self._window[i - self._window_start]
            if isinstance(item, dict) and item.get("_msg_id") == msg_id:  # pyright: ignore[reportUnnecessaryIsInstance]
                return True
        # 3. Check point cache.
        for item in self._point_cache.values():
            if isinstance(item, dict) and item.get("_msg_id") == msg_id:  # pyright: ignore[reportUnnecessaryIsInstance]
                return True
        # 4. Check persisted prefix via SQLite PK when an unloaded prefix exists.
        if self._base_head is not None and self._conversation_id:
            if (
                self._window_start == 0
                or self._tail_cut == 0
                or self._base_head.canonical_count == 0
            ):
                return False
            self._guard_sync_miss(0)
            lookup = self.prefix_lookup_snapshot((msg_id,))
            return bool(lookup and msg_id in lookup())
        return False

    def loaded_existing_ids(self, msg_ids: Sequence[str]) -> Tuple[Set[str], List[str]]:
        """Classify ``msg_ids`` against live in-memory window/point-cache with zero I/O.

        Reads each message dict's current ``_msg_id`` directly (catching in-place
        dict mutations) and short-circuits ``missing`` to ``[]`` whenever there is
        no unloaded persisted prefix (``window_start == 0`` or unbound list).
        """
        wanted: List[str] = list(dict.fromkeys(mid for mid in msg_ids if mid))
        if not wanted:
            return set(), []
        wanted_set: Set[str] = set(wanted)
        found: Set[str] = set()
        for item in self._window:
            if isinstance(item, dict):  # pyright: ignore[reportUnnecessaryIsInstance]
                mid = item.get("_msg_id")
                if isinstance(mid, str) and mid in wanted_set:
                    found.add(mid)
                    if len(found) == len(wanted_set):
                        return found, []
        for item in self._point_cache.values():
            if isinstance(item, dict):  # pyright: ignore[reportUnnecessaryIsInstance]
                mid = item.get("_msg_id")
                if isinstance(mid, str) and mid in wanted_set:
                    found.add(mid)
                    if len(found) == len(wanted_set):
                        return found, []
        if (
            self._window_start == 0
            or self._base_head is None
            or not self._conversation_id
            or self._tail_cut == 0
            or self._base_head.canonical_count == 0
        ):
            return found, []
        return found, [mid for mid in wanted if mid not in found]

    def _truncation_anchor(self) -> Tuple[Optional[str], Optional[int]]:
        """Return ``(anchor_msg_id, anchor_logical_index)`` when truncated below base count."""
        if self._tail_cut >= self._tracked_base_count or self._tail_cut <= 0:
            return None, None
        anchor_idx = self._tail_cut - 1
        anchor: Any = None
        if anchor_idx >= self._window_start:
            widx = anchor_idx - self._window_start
            if 0 <= widx < len(self._window):
                anchor = self._window[widx]
        elif anchor_idx in self._point_cache:
            anchor = self._point_cache[anchor_idx]
        if isinstance(anchor, dict):
            raw_aid = cast(Dict[str, Any], anchor).get("_msg_id")
            if isinstance(raw_aid, str) and raw_aid:
                return raw_aid, None
        return None, anchor_idx

    def prefix_boundary_snapshot(
        self,
    ) -> Tuple[Optional[HistoryHead], int, int, int, Optional[str], Optional[int]]:
        """Immutable persisted-prefix boundary snapshot (including live anchor ``_msg_id``)."""
        anchor_id, anchor_logical_idx = self._truncation_anchor()
        return (
            self._base_head,
            self._window_start,
            self._tail_cut,
            self._tracked_base_count,
            anchor_id,
            anchor_logical_idx,
        )

    def prefix_lookup_snapshot(self, missing_ids: Sequence[str]) -> Optional[Callable[[], Set[str]]]:
        """Build a pure read-only SQLite PK lookup closure for unloaded prefix IDs.

        Captures only immutable scalars on the caller's thread so an async caller
        can run the closure via ``asyncio.to_thread`` with zero side effects, zero
        cross-thread access to ``MessageList``, and zero body reads.
        """
        ids_tuple: Tuple[str, ...] = tuple(dict.fromkeys(mid for mid in missing_ids if mid))
        if (
            not ids_tuple
            or self._window_start == 0
            or self._base_head is None
            or not self._conversation_id
            or self._tail_cut == 0
            or self._base_head.canonical_count == 0
        ):
            return None
        cid = self._conversation_id
        owner_id = self._owner_id
        tail_cut = self._tail_cut
        tracked_base_count = self._tracked_base_count
        leaf_storage_index = self._base_head.leaf_storage_index
        base_canonical_count = self._base_head.canonical_count
        anchor_id, anchor_logical_idx = self._truncation_anchor()

        def _query_prefix() -> Set[str]:
            return canonical_prefix_membership(
                cid,
                ids_tuple,
                owner_id=owner_id,
                leaf_storage_index=leaf_storage_index if tail_cut >= tracked_base_count else None,
                anchor_msg_id=anchor_id,
                anchor_logical_index=anchor_logical_idx,
                fallback_canonical_count=base_canonical_count,
            )

        return _query_prefix

    async def existing_ids_async(self, msg_ids: Sequence[str]) -> Set[str]:
        """Bounded async membership check offloading ONLY read-only prefix PK lookup.

        After ``await asyncio.to_thread(...)`` returns to the coroutine, ALWAYS
        re-verifies live in-memory IDs (catching in-place dict ``_msg_id`` edits,
        appends, and pops) as well as the persisted prefix boundary snapshot.
        """
        if not msg_ids:
            return set()
        for _attempt in range(3):
            prefix_before = self.prefix_boundary_snapshot()
            found, missing = self.loaded_existing_ids(msg_ids)
            if not missing:
                return found
            lookup = self.prefix_lookup_snapshot(missing)
            if lookup is None:
                return found
            prefix_found = await asyncio.to_thread(lookup)
            if self.prefix_boundary_snapshot() != prefix_before:
                continue
            loaded_now, _ = self.loaded_existing_ids(msg_ids)
            if not loaded_now.issuperset(found):
                # An ID that was in memory before await vanished (e.g. in-place
                # dict edit or pop); retry so cold-prefix membership is exact.
                continue
            return loaded_now | prefix_found
        loaded_final, missing_final = self.loaded_existing_ids(msg_ids)
        if not missing_final:
            return loaded_final
        raise RuntimeError(
            "session messages mutated concurrently during bounded prefix ID lookup"
        )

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
        if 0 <= index < len(self) and self.is_loaded(index):
            cur = self.raw_at(index)
            if cur is message or (
                isinstance(cur, dict) and cur.get("_msg_id") == message.get("_msg_id")  # pyright: ignore[reportUnnecessaryIsInstance]
            ):
                self._overlay_dirty.discard(index)
                if index < self._verified_prefix_until:
                    self._verified_prefix_epoch = None
                if self._base_head is not None and not self.has_pending_changes:
                    self._base_head = new_head
                    self._tracked_base_count = new_head.canonical_count
                    self._tail_cut = min(len(self), new_head.canonical_count)
                elif self._base_head is not None:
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
                if self._window_start <= idx < len(self):
                    del self._window[idx - self._window_start]
        if inserted_unseen and insert_at is not None:
            pos = max(self._window_start, min(insert_at, len(self)))
            wpos = pos - self._window_start
            self._window[wpos:wpos] = list(inserted_unseen)
            rebind_from = min(pos, old_cut)
        else:
            rebind_from = old_cut
        # Keep _base_slot accurate on any already-wrapped messages in the touched window.
        start_rebind = max(self._window_start, rebind_from)
        for i in range(start_rebind, len(self)):
            item = self._window[i - self._window_start]
            if isinstance(item, _TrackedMessage):
                item._base_slot = i  # pyright: ignore[reportPrivateUsage]
        if self._base_head is not None and new_head.prefix_epoch != self._base_head.prefix_epoch:
            self._verified_prefix_epoch = None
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
            if new_cut < self._verified_prefix_until:
                self._verified_prefix_epoch = None

    def _mark_message_dirty(self, msg: _TrackedMessage) -> None:
        if self._suppress_dirty:
            return
        slot = msg._base_slot  # pyright: ignore[reportPrivateUsage]
        if not (0 <= slot < self._tail_cut):
            return
        if slot >= self._window_start:
            widx = slot - self._window_start
            if 0 <= widx < len(self._window) and self._window[widx] is msg:
                self._overlay_dirty.add(slot)
                if slot < self._verified_prefix_until:
                    self._verified_prefix_epoch = None
        elif self._point_cache.get(slot) is msg:
            self._overlay_dirty.add(slot)
            if slot < self._verified_prefix_until:
                self._verified_prefix_epoch = None

    def _wrap_at(self, idx: int) -> Dict[str, Any]:
        if idx >= self._window_start:
            widx = idx - self._window_start
            item = self._window[widx]
            if isinstance(item, _TrackedMessage):
                item._base_slot = idx  # pyright: ignore[reportPrivateUsage]
                return item
            if isinstance(item, dict):  # pyright: ignore[reportUnnecessaryIsInstance]
                wrapped = _TrackedMessage(item, self, idx)
                self._window[widx] = wrapped
                return wrapped
            return item
        item = self._fetch_prefix_slot(idx)
        if isinstance(item, _TrackedMessage):
            item._base_slot = idx  # pyright: ignore[reportPrivateUsage]
            return item
        if isinstance(item, dict):  # pyright: ignore[reportUnnecessaryIsInstance]
            wrapped = _TrackedMessage(item, self, idx)
            self._point_cache[idx] = wrapped
            return wrapped
        return item

    # ── MutableSequence Protocol ────────────────────────────────────────────

    @override
    def __len__(self) -> int:
        return self._window_start + len(self._window)

    @overload
    def __getitem__(self, index: SupportsIndex, /) -> Dict[str, Any]: ...
    @overload
    def __getitem__(self, index: slice, /) -> List[Dict[str, Any]]: ...

    @override
    def __getitem__(self, index: Union[SupportsIndex, slice], /) -> Any:
        n = len(self)
        if isinstance(index, slice):
            start, stop, step = index.indices(n)
            rng = range(start, stop, step)
            count = len(rng)
            if count == 0:
                return []
            if step == 1 and start >= self._window_start:
                if count <= 256:
                    return [self._wrap_at(i) for i in rng]
                return self._window[start - self._window_start : stop - self._window_start]
            if step == 1 and start < self._window_start and count > 1 and self._range_loader is not None:
                # Batch-load the prefix part rather than N single-slot queries.
                prefix_end = min(stop, self._window_start)
                out: List[Dict[str, Any]] = []
                for batch in self.iter_batches(start=start, end=prefix_end, batch_size=500):
                    out.extend(batch)
                if stop > self._window_start:
                    out.extend(self._window[0 : stop - self._window_start])
                return out
            return [self._wrap_at(i) for i in rng]
        idx = index.__index__()
        if idx < 0:
            idx += n
        if idx < 0 or idx >= n:
            raise IndexError("message index out of range")
        return self._wrap_at(idx)

    @override
    def __iter__(self) -> Iterator[Dict[str, Any]]:
        n = len(self)
        if self._window_start == 0:
            if n <= 1024:
                for i in range(n):
                    yield self._wrap_at(i)
                return
            yield from self._window
            return
        # Windowed: explicit batched prefix iteration (guarded on event loop), then window.
        for batch in self.iter_batches(start=0, end=self._window_start, batch_size=500):
            yield from batch
        for i in range(self._window_start, n):
            yield self._wrap_at(i)

    @override
    def __reversed__(self) -> Iterator[Dict[str, Any]]:
        # Yield active window newest-first with zero prefix I/O unless caller keeps pulling.
        for i in range(len(self) - 1, self._window_start - 1, -1):
            yield self._wrap_at(i)
        if self._window_start > 0:
            pos = self._window_start
            while pos > 0:
                lo = max(0, pos - 500)
                if all(i in self._point_cache for i in range(lo, pos)):
                    for i in range(pos - 1, lo - 1, -1):
                        yield self._wrap_at(i)
                else:
                    self._guard_sync_miss(pos - 1)
                    if self._range_loader is not None:
                        fetched = self._range_loader(lo, pos)
                        for off in range(len(fetched) - 1, -1, -1):
                            idx = lo + off
                            yield self._point_cache.get(idx, fetched[off])
                    else:
                        for i in range(pos - 1, lo - 1, -1):
                            yield self._wrap_at(i)
                pos = lo

    def iter_reversed_before(
        self,
        upper: int,
        *,
        batch_size: int = 256,
    ) -> Iterator[Tuple[int, Dict[str, Any]]]:
        """Yield ``(logical_index, msg)`` descending from ``min(upper, len) - 1`` down to 0.

        Reads the loaded window in memory first, then falls back to batched prefix
        range loads so callers (e.g. ``gather_recent_tool_results_for_reinject``)
        never trigger per-slot SQLite ``OFFSET`` scans on windowed histories.
        """
        hi = min(int(upper), len(self))
        if hi <= 0:
            return
        win_lo = min(self._window_start, hi)
        for i in range(hi - 1, win_lo - 1, -1):
            yield i, self._wrap_at(i)
        if win_lo <= 0:
            return
        step = max(1, int(batch_size))
        pos = win_lo
        while pos > 0:
            lo = max(0, pos - step)
            if all(i in self._point_cache for i in range(lo, pos)):
                for i in range(pos - 1, lo - 1, -1):
                    yield i, self._wrap_at(i)
            else:
                self._guard_sync_miss(pos - 1)
                if self._range_loader is not None:
                    fetched = self._range_loader(lo, pos)
                    for off in range(len(fetched) - 1, -1, -1):
                        idx = lo + off
                        yield idx, self._point_cache.get(idx, fetched[off])
                else:
                    for i in range(pos - 1, lo - 1, -1):
                        yield i, self._wrap_at(i)
            pos = lo

    @override
    def append(self, value: Dict[str, Any], /) -> None:
        if self._expected_external_tail:
            expected_id, expected_head = self._expected_external_tail[0]
            if isinstance(value, dict) and str(value.get("_msg_id") or "") == expected_id:  # pyright: ignore[reportUnnecessaryIsInstance]
                self._expected_external_tail.popleft()
                self._window.append(value)
                if self._tail_cut == self._tracked_base_count and len(self) == self._tail_cut + 1:
                    self._tail_cut += 1
                    self._tracked_base_count += 1
                    if not self._expected_external_tail:
                        self._base_head = expected_head
                return
            self._expected_external_tail.clear()
        self._window.append(value)

    @override
    def extend(self, values: Iterable[Dict[str, Any]], /) -> None:
        items = list(values)
        if not items:
            return
        if self._expected_external_tail:
            for item in items:
                self.append(item)
            return
        self._window.extend(items)

    @override
    def insert(self, index: int, value: Dict[str, Any], /) -> None:
        self._expected_external_tail.clear()
        n = len(self)
        idx = index.__index__()
        if idx < 0:
            idx = max(0, n + idx)
        elif idx > n:
            idx = n
        if idx < self._window_start:
            self.expand_window_to(idx)
        self._window.insert(idx - self._window_start, value)
        if idx < self._tail_cut:
            self._set_tail_cut(idx)

    @override
    def pop(self, index: int = -1, /) -> Dict[str, Any]:
        self._expected_external_tail.clear()
        n = len(self)
        if n == 0:
            raise IndexError("pop from empty MessageList")
        idx = index.__index__()
        if idx < 0:
            idx += n
        if idx < 0 or idx >= n:
            raise IndexError("pop index out of range")
        if idx < self._window_start:
            self.expand_window_to(idx)
        val = self._window.pop(idx - self._window_start)
        if idx < self._tail_cut:
            self._set_tail_cut(idx)
        return val

    @override
    def clear(self) -> None:
        self._expected_external_tail.clear()
        self._window.clear()
        self._point_cache.clear()
        self._window_start = 0
        self._set_tail_cut(0)

    @override
    def reverse(self) -> None:
        self._expected_external_tail.clear()
        if len(self) > 1:
            if self._window_start > 0:
                self.expand_window_to(0)
            self._window.reverse()
            self._set_tail_cut(0)

    def sort(self, *, key: Any = None, reverse: bool = False) -> None:
        self._expected_external_tail.clear()
        if len(self) > 1:
            if self._window_start > 0:
                self.expand_window_to(0)
            self._window.sort(key=key, reverse=reverse)
            self._set_tail_cut(0)

    @override
    def __delitem__(self, index: Union[SupportsIndex, slice], /) -> None:
        self._expected_external_tail.clear()
        n = len(self)
        if isinstance(index, slice):
            start, stop, step = index.indices(n)
            if step == 1:
                if start >= stop:
                    return
                if start >= self._window_start:
                    del self._window[start - self._window_start : stop - self._window_start]
                elif stop == n:
                    # Tail truncation reaching into unloaded prefix: O(1), zero prefix load!
                    self._window.clear()
                    self._window_start = start
                    if self._point_cache:
                        self._point_cache = {
                            k: v for k, v in self._point_cache.items() if k < start
                        }
                else:
                    self.expand_window_to(start)
                    del self._window[start - self._window_start : stop - self._window_start]
                if start < self._tail_cut:
                    self._set_tail_cut(start)
            else:
                deleted = range(start, stop, step)
                if not deleted:
                    return
                first = min(deleted[0], deleted[-1])
                if first < self._window_start:
                    self.expand_window_to(first)
                for i in sorted(deleted, reverse=True):
                    del self._window[i - self._window_start]
                if first < self._tail_cut:
                    self._set_tail_cut(first)
            return
        idx = index.__index__()
        if idx < 0:
            idx += n
        if idx < 0 or idx >= n:
            raise IndexError("message index out of range")
        if idx < self._window_start:
            self.expand_window_to(idx)
        del self._window[idx - self._window_start]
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
            # Fast path 2: ``msgs[:] = new_seq`` — keep maximal identical prefix when unwindowed.
            if typed_slice == slice(None):
                new_items: List[Dict[str, Any]] = list(value)
                if self._window_start == 0:
                    limit = min(self._tail_cut, len(new_items))
                    prefix = 0
                    while prefix < limit and self._window[prefix] is new_items[prefix]:
                        prefix += 1
                    self._window[:] = new_items
                    if prefix < self._tail_cut:
                        self._set_tail_cut(prefix)
                else:
                    self._window_start = 0
                    self._point_cache.clear()
                    self._window = new_items
                    self._set_tail_cut(0)
                return
            start, stop, step = typed_slice.indices(n)
            new_slice_items: List[Dict[str, Any]] = list(value)
            if step == 1:
                if start >= self._window_start:
                    self._window[start - self._window_start : stop - self._window_start] = new_slice_items
                elif stop == n:
                    self._window = new_slice_items
                    self._window_start = start
                    if self._point_cache:
                        self._point_cache = {
                            k: v for k, v in self._point_cache.items() if k < start
                        }
                else:
                    self.expand_window_to(start)
                    self._window[start - self._window_start : stop - self._window_start] = new_slice_items
                if start < self._tail_cut:
                    self._set_tail_cut(start)
            else:
                touched = range(start, stop, step)
                if touched:
                    first = min(touched[0], touched[-1])
                    if first < self._window_start:
                        self.expand_window_to(first)
                    if len(new_slice_items) != len(touched):
                        raise ValueError(
                            f"attempt to assign sequence of size {len(new_slice_items)} "
                            f"to extended slice of size {len(touched)}"
                        )
                    for i, item in zip(touched, new_slice_items):
                        self._window[i - self._window_start] = item
                    if first < self._tail_cut:
                        self._set_tail_cut(first)
            return
        idx: int = index.__index__()
        if idx < 0:
            idx += n
        if idx < 0 or idx >= n:
            raise IndexError("message index out of range")
        new_item: Dict[str, Any] = value
        if idx >= self._window_start:
            widx = idx - self._window_start
            old_item = self._window[widx]
            self._window[widx] = new_item
        else:
            old_item = self._fetch_prefix_slot(idx)
            self._point_cache[idx] = new_item
        if idx < self._tail_cut and new_item is not old_item:
            old_id: Any = old_item.get("_msg_id") if isinstance(old_item, dict) else None  # pyright: ignore[reportUnnecessaryIsInstance]
            new_id: Any = new_item.get("_msg_id") if isinstance(new_item, dict) else None  # pyright: ignore[reportUnnecessaryIsInstance]
            if old_id and new_id and old_id != new_id:
                self._set_tail_cut(idx)
            else:
                self._overlay_dirty.add(idx)
                if idx < self._verified_prefix_until:
                    self._verified_prefix_epoch = None

    @override
    def __iadd__(self, values: Iterable[Dict[str, Any]], /) -> "MessageList":
        self.extend(values)
        return self

    def __add__(self, other: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return list(self) + list(other)

    def __radd__(self, other: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return list(other) + list(self)

    def copy(self) -> List[Dict[str, Any]]:
        return list(self)

    @override
    def __eq__(self, other: object) -> bool:
        if other is self:
            return True
        if isinstance(other, (list, MessageList)):
            other_seq = cast(Sequence[Any], other)
            if len(self) != len(other_seq):
                return False
            if self._window_start == 0 and isinstance(other, list):
                return self._window == other
            return all(a == b for a, b in zip(self, other_seq))
        return NotImplemented

    @override
    def __repr__(self) -> str:
        if self._window_start == 0:
            return f"MessageList({self._window!r})"
        return (
            f"MessageList(len={len(self)}, window_start={self._window_start}, "
            f"loaded={len(self._window)}, cached_points={len(self._point_cache)})"
        )


async def collect_recent_messages_async(
    messages: Sequence[Dict[str, Any]],
    predicate: Callable[[Dict[str, Any]], bool],
    *,
    limit: int,
    batch_size: int = 64,
) -> List[Dict[str, Any]]:
    """Collect up to ``limit`` newest matching messages without blocking the event loop."""
    if limit <= 0 or not messages:
        return []
    if isinstance(messages, MessageList):
        fast = messages.try_recent_matching_loaded(predicate, limit=limit)
        if fast is not None:
            return fast
        return await asyncio.to_thread(
            messages.recent_matching, predicate, limit=limit, batch_size=batch_size,
        )
    collected: List[Dict[str, Any]] = []
    for i in range(len(messages) - 1, -1, -1):
        msg = messages[i]
        if predicate(msg):
            collected.append(msg)
            if len(collected) >= limit:
                break
    collected.reverse()
    return collected


async def collect_recent_suffix_async(
    messages: Sequence[Dict[str, Any]],
    stop_predicate: Callable[[Dict[str, Any]], bool],
    *,
    count: int,
    batch_size: int = 64,
) -> List[Dict[str, Any]]:
    """Collect chronological tail suffix covering ``count`` newest ``stop_predicate`` matches."""
    if count <= 0 or not messages:
        return []
    if isinstance(messages, MessageList):
        fast = messages.try_recent_suffix_loaded(stop_predicate, count=count)
        if fast is not None:
            return fast
        return await asyncio.to_thread(
            messages.recent_suffix_covering, stop_predicate, count=count, batch_size=batch_size,
        )
    hits = 0
    for i in range(len(messages) - 1, -1, -1):
        if stop_predicate(messages[i]):
            hits += 1
            if hits >= count:
                return list(messages[i:])
    return list(messages)


__all__ = [
    "MessageDelta",
    "MessageList",
    "collect_recent_messages_async",
    "collect_recent_suffix_async",
]
