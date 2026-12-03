"""Chat run admission: which process may start a run for a conversation, one at a time.

Ownership is decided by routing, not by a shared lease table. Every conversation
hashes to exactly one shard; one OS process owns a shard, proven by an exclusive
``flock`` on that shard's lock file. Inside the owning process, admission is an
ordinary in-process lock per conversation, and "is a run active" is answered by
the in-memory run handles (``runtime.active_run`` — durable run records only
mark runs still waiting to be resumed). Nothing outlives the process: when it
dies, its file lock and its admission locks die with it, so there is no orphaned
lock for the next process to wait out.

Deployment status — read before scaling out:
  * Production runs ONE shard (``FLOPS_CONVERSATION_SHARDS`` unset → 1). Every
    conversation belongs to the single worker; the ownership check never fails.
  * The multi-shard shape (hashing, per-shard lock files, the not-owner check) is
    implemented so callers do not change later, but it has NOT been exercised
    with more than one process.
  * Not implemented: forwarding a request to the owning shard (SSE passthrough,
    key and auth propagation, waiting out the owner's reload) and handing
    conversations over when the shard count changes. Until both exist, a
    non-owned conversation is refused with :class:`NotOwner`; change the shard
    count only with every worker stopped.
"""

from __future__ import annotations

import asyncio
import fcntl
import os
import time
import zlib
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import AsyncGenerator, Dict, Literal, Optional

SHARD_COUNT_ENV = "FLOPS_CONVERSATION_SHARDS"
SHARD_INDEX_ENV = "FLOPS_CONVERSATION_SHARD_INDEX"


class AdmissionBusy(Exception):
    """Another admission for the same conversation holds the slot."""


class NotOwner(Exception):
    """The conversation hashes to a shard this process does not own."""


@dataclass(frozen=True)
class ShardConfig:
    count: int = 1
    index: int = 0

    def __post_init__(self) -> None:
        if self.count < 1 or not 0 <= self.index < self.count:
            raise ValueError(f"invalid conversation shard {self.index} of {self.count}")

    @classmethod
    def from_env(cls) -> "ShardConfig":
        return cls(int(os.getenv(SHARD_COUNT_ENV) or 1), int(os.getenv(SHARD_INDEX_ENV) or 0))

    def owns(self, conversation_id: str) -> bool:
        return shard_of(conversation_id, self.count) == self.index


def shard_of(conversation_id: str, shard_count: int) -> int:
    """Stable across processes and restarts (unlike ``hash()``)."""
    return zlib.crc32(conversation_id.encode("utf-8")) % shard_count


# ── Shard claim: one process per shard ──────────────────────────────────────

_claimed_path: Optional[Path] = None
_claimed_fd: Optional[int] = None


def claim_shard(lock_dir: Path, config: ShardConfig, *, wait_seconds: float = 30.0) -> Path:
    """Take the shard's exclusive file lock for the life of this process.

    Idempotent within a process. Waits ``wait_seconds`` for a previous owner to
    finish exiting (a reload stops the old worker before the new one starts, so
    the wait is normally zero), then refuses: a live holder means a second
    worker is serving the same data. The kernel drops the lock when the process
    exits, however it exits.
    """
    global _claimed_path, _claimed_fd
    path = lock_dir / f"flops-conversation-shard-{config.index}.lock"
    if _claimed_path is not None:
        if _claimed_path == path:
            return path
        raise RuntimeError(f"process already owns {_claimed_path}, cannot also claim {path}")
    lock_dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.monotonic() >= deadline:
                holder = os.pread(fd, 200, 0).decode("utf-8", "replace").strip()
                os.close(fd)
                raise RuntimeError(f"conversation shard {path} is held by another live process: {holder}")
            time.sleep(0.25)
    os.ftruncate(fd, 0)
    os.pwrite(fd, f"pid={os.getpid()} shard={config.index}/{config.count}\n".encode(), 0)
    _claimed_path, _claimed_fd = path, fd
    return path


# ── Per-conversation admission inside the owning process ─────────────────────

@dataclass
class _Slot:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    users: int = 0  # admissions holding or waiting; the slot is dropped at zero
    holder: Optional["asyncio.Task[object]"] = None


class AdmissionGate:
    def __init__(self, config: Optional[ShardConfig] = None) -> None:
        self.config = config or ShardConfig()
        self._slots: Dict[str, _Slot] = {}

    @asynccontextmanager
    async def admit(
        self, conversation_id: str, *, timeout: Optional[float], slot_key: str = "",
    ) -> AsyncGenerator[None, None]:
        """Hold the conversation's admission slot for the duration of the block.

        Ownership is decided by ``conversation_id``; ``slot_key`` (default: the
        conversation id) names the mutual-exclusion slot.

        ``timeout=None`` waits as long as it takes (holders are live by
        construction); ``timeout=0`` never waits.  Raises :class:`AdmissionBusy`
        on timeout or when the current task already holds this slot — an
        asyncio lock is not reentrant, so nesting would otherwise deadlock.
        """
        if not self.config.owns(conversation_id):
            # Multi-shard forwarding to the owner belongs here; see module docstring.
            raise NotOwner(conversation_id)
        key = slot_key or conversation_id
        slot = self._slots.get(key)
        if slot is None:
            slot = self._slots[key] = _Slot()
        slot.users += 1
        try:
            if slot.holder is not None and slot.holder is asyncio.current_task():
                raise AdmissionBusy(conversation_id)
            if timeout == 0 and slot.users > 1:
                raise AdmissionBusy(conversation_id)
            if not await _acquire(slot.lock, timeout):
                raise AdmissionBusy(conversation_id)
            slot.holder = asyncio.current_task()
            try:
                yield
            finally:
                slot.holder = None
                slot.lock.release()
        finally:
            slot.users -= 1
            if slot.users == 0 and self._slots.get(key) is slot:
                del self._slots[key]

    def slot_count(self) -> int:
        return len(self._slots)


async def _acquire(lock: asyncio.Lock, timeout: Optional[float]) -> bool:
    if timeout is None:
        await lock.acquire()
        return True
    waiter = asyncio.ensure_future(lock.acquire())
    try:
        done, _ = await asyncio.wait({waiter}, timeout=timeout)
    except BaseException:
        _abandon(lock, waiter)
        raise
    if waiter in done:
        return waiter.result()
    _abandon(lock, waiter)
    return False


def _abandon(lock: asyncio.Lock, waiter: "asyncio.Task[Literal[True]]") -> None:
    """Cancel a pending acquire; if it won the lock before the cancel landed, give it back."""

    def _release_if_acquired(fut: "asyncio.Task[Literal[True]]") -> None:
        if not fut.cancelled() and fut.exception() is None and fut.result():
            lock.release()

    waiter.add_done_callback(_release_if_acquired)
    waiter.cancel()
