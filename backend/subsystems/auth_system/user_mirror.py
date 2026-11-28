"""Publish a committed user revision to the legacy Redis profile mirror."""
from __future__ import annotations

import json

from redis import WatchError

from infra.redis_types import SyncRedisLike
from infra.sqlite import get_conn

from .data.user_mutation import UserRevision, acknowledge_publication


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
