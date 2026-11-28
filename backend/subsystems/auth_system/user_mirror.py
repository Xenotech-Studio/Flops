"""Publish a committed user revision to the legacy Redis profile mirror."""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Callable

from redis import WatchError

from infra.redis_types import SyncRedisLike
from infra.sqlite import get_conn, transaction

from .code_store import EMAIL_INDEX_PREFIX, PHONE_INDEX_PREFIX
from .data.user_mutation import UserRevision, acknowledge_publication, pending_users

log = logging.getLogger(__name__)


def publish_user_revision(redis: SyncRedisLike, user: UserRevision) -> bool:
    """Apply a revision atomically, then acknowledge it in SQLite.

    A connection failure leaves the revision pending. A retry after an
    ambiguous Redis EXEC result compares the stored revision before applying.
    Contact index ownership is handled separately from this profile mirror.
    """
    if get_conn().in_transaction:
        raise RuntimeError("User revisions can only be published after SQL commit")
    version_key = f"user_mirror_revision:{user.user_id}"
    profile_key = f"user:{user.user_id}"
    archive_key = f"user_deleted:{user.user_id}"
    profile = json.dumps(user.profile, ensure_ascii=False, allow_nan=False)
    archive = json.dumps(user.deletion_archive, ensure_ascii=False, allow_nan=False)
    try:
        with redis.pipeline() as pipe:
            pipe.watch(version_key, "users:index")
            version = pipe.get(version_key)
            if version is None or int(version) < user.revision:
                # Validate the watched list type before queuing writes.
                pipe.scard("users:index")
                pipe.multi()
                if user.profile is None:
                    pipe.delete(profile_key)
                    pipe.srem("users:index", user.user_id)
                else:
                    pipe.set(profile_key, profile)
                    pipe.sadd("users:index", user.user_id)
                if user.deletion_archive is not None:
                    pipe.set(archive_key, archive)
                pipe.set(version_key, user.revision)
                pipe.execute()
    except WatchError:
        return False
    acknowledge_publication(user.user_id, user.revision)
    return True


def publish_pending_contacts(redis: SyncRedisLike, *, limit: int = 100) -> int:
    """Replay contact changes in SQL lock order, including released reservations."""
    if limit < 1:
        raise ValueError("Publication limit must be positive")

    with transaction(immediate=True) as conn:
        rows = conn.execute("""
            SELECT channel, address, user_id FROM user_contact_owners
            WHERE pending = 1 ORDER BY channel, address LIMIT ?
        """, (limit,)).fetchall()
        if not rows:
            return 0
        with redis.pipeline() as pipe:
            for row in rows:
                prefix = EMAIL_INDEX_PREFIX if row["channel"] == "email" else PHONE_INDEX_PREFIX
                key = prefix + row["address"]
                if row["user_id"] is None:
                    pipe.delete(key)
                else:
                    pipe.set(key, row["user_id"])
            pipe.execute()
        conn.executemany(
            "UPDATE user_contact_owners SET pending = 0 WHERE channel = ? AND address = ?",
            [(row["channel"], row["address"]) for row in rows],
        )
        return len(rows)


def replay_user_mirror(redis: SyncRedisLike) -> None:
    for revision in pending_users():
        publish_user_revision(redis, revision)
    if not pending_users(limit=1):
        publish_pending_contacts(redis)


async def run_user_mirror_worker(redis_provider: Callable[[], SyncRedisLike]) -> None:
    """Retry durable publications while the authoritative account mode runs."""
    while True:
        try:
            await asyncio.to_thread(replay_user_mirror, redis_provider())
        except Exception:
            log.warning("User mirror replay will retry")
        await asyncio.sleep(2)
